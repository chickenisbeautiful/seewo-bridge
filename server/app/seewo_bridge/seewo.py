"""HTTP client for the Seewo Cloud Class mini-program backend.

Mirrors what the PowerShell verification script (``Test-SeewoChat.ps1``) does:

* ``POST /class/apis.json?action=<ACTION>`` with a JSON body ``{action, params}``
  and the session cookies; ``data`` in the reply may be ``scData:<base64 JSON>``;
* upload: ``GET /class/getIp`` -> ``POST_FILE_V1_FILE_UPLOADPOLICY`` -> hand-built
  multipart POST to the object-storage URL returned by the policy.
"""

from __future__ import annotations

import base64
import binascii
import http.client
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid

log = logging.getLogger("seewo_bridge.seewo")

BASE_URL = "https://m-campus.seewo.com"
USER_AGENT = "seewo-bridge/1.0"

ACTION_NOTES = "GET_KIDNOTE_V1_BYPARENTUID_BYCHILDUID_NOTES"
ACTION_SEND_NOTE = "POST_KIDNOTE_V1_NOTE"
ACTION_UPLOAD_POLICY = "POST_FILE_V1_FILE_UPLOADPOLICY"

UPLOAD_APP_ID = 32475
# The mini-program asks for a 7 day cookie (6048e5 ms). The server signs whatever
# maxAge it is given (measured up to 700 days), so the token - not this cookie -
# is what limits an unattended session.
COOKIE_MAX_AGE_MS = 604_800_000

MAX_TEXT_LENGTH = 200
MAX_CARD_TEXT_LENGTH = 200
EMOJI_ID_RE = re.compile(r"^(?:[1-9]|1[0-9]|2[0-4])$")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
MAX_RESPONSE_BYTES = 32 * 1024 * 1024

_WS_RE = re.compile(r"\s+")
_IMAGE_EXT_RE = re.compile(r"\.(png|jpe?g)$", re.IGNORECASE)


class SeewoError(Exception):
    """A failure while talking to the Seewo backend.

    kind:
      ``auth``      HTTP 401/403 from the API: the token is no longer accepted
      ``api``       HTTP 2xx but the API reported a failure code
      ``http``      any other non-2xx status
      ``protocol``  unexpected reply format (e.g. a WAF HTML page)
      ``network``   timeout / connection problem
    """

    def __init__(self, kind: str, message: str, *, http_status=None, api_code=None, api_status=None, body=None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.http_status = http_status
        self.api_code = api_code
        self.api_status = api_status
        self.body = body

    def to_dict(self) -> dict:
        info = {"kind": self.kind, "message": self.message}
        for name in ("http_status", "api_code", "api_status", "body"):
            value = getattr(self, name)
            if value is not None:
                info[name] = value
        return info


def json_bytes(payload) -> bytes:
    """Compact UTF-8 JSON, like PowerShell's ConvertTo-Json -Compress."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def snippet(body: bytes, limit: int = 200) -> str:
    if not body:
        return ""
    text = body[:limit].decode("utf-8", "replace")
    return "".join(ch if ch.isprintable() else " " for ch in text)


def decode_sc_data(payload: dict) -> dict:
    """Replace ``payload["data"]`` with the decoded ``scData:<base64>`` object."""
    data = payload.get("data")
    if isinstance(data, str) and data.startswith("scData:"):
        compact = _WS_RE.sub("", data[len("scData:"):])
        try:
            decoded = base64.b64decode(compact, validate=True)
            payload["data"] = json.loads(decoded.decode("utf-8"))
        except (binascii.Error, ValueError, UnicodeDecodeError) as err:
            raise SeewoError("protocol", f"undecodable scData payload ({type(err).__name__})") from None
    return payload


def detect_image(data: bytes) -> tuple[str, str]:
    """Return ``(mime, extension)`` for PNG/JPEG bytes, decided by magic bytes."""
    if data.startswith(PNG_MAGIC):
        return "image/png", ".png"
    if data.startswith(JPEG_MAGIC):
        return "image/jpeg", ".jpg"
    raise ValueError("only PNG and JPEG images are supported")


def upload_filename(filename: str, extension: str) -> str:
    """A plain ASCII file name for the multipart header, with the detected extension."""
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    base = _IMAGE_EXT_RE.sub("", base)
    cleaned = "".join(ch if 0x20 <= ord(ch) < 0x7F and ch not in '"%' else "_" for ch in base).strip(". ")
    return (cleaned[:100] or "image") + extension


def build_upload_multipart(fields, file_bytes: bytes, filename: str, mime: str) -> tuple[bytes, str]:
    """Build the multipart body in exactly the layout the storage service accepts.

    Lessons from the PowerShell port: the boundary is sent unquoted, every field
    ``name`` is quoted, the file part starts with Content-Disposition (then
    Content-Type), and no per-part Content-Length is emitted.
    """
    boundary = "----SeewoBridge" + uuid.uuid4().hex
    chunks = []
    for field in fields:
        if not isinstance(field, dict):
            continue
        name = field.get("name") if "name" in field else field.get("key")
        if name is None:
            continue
        value = field.get("value")
        text = "" if value is None else value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{str(name).replace(chr(34), "")}"\r\n\r\n'.encode("ascii")
            + text.encode("utf-8")
            + b"\r\n"
        )
    chunks.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"'
            f"\r\nContent-Type: {mime}\r\n\r\n"
        ).encode("ascii")
        + file_bytes
        + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def parse_set_cookie(header: str) -> tuple[str, str]:
    name, sep, rest = header.strip().partition("=")
    if not sep:
        raise SeewoError("protocol", "malformed Set-Cookie header")
    value = rest.split(";", 1)[0].strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        value = value[1:-1]
    return name.strip(), value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface redirects as errors instead of silently re-POSTing elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


class SeewoClient:
    """Stateless client: one request per call, no cookies kept between calls."""

    def __init__(self, base_url: str = BASE_URL, *, timeout: float = 30.0, proxy: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        handlers = [_NoRedirect(), urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {})]
        self._opener = urllib.request.build_opener(*handlers)

    # -- transport -----------------------------------------------------------------
    def _send(self, url: str, data: bytes | None, headers: dict, method: str = "POST") -> tuple[int, object, bytes]:
        request = urllib.request.Request(url, data=data, method=method, headers={"User-agent": USER_AGENT, **headers})
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                return response.status, response.headers, response.read(MAX_RESPONSE_BYTES)
        except urllib.error.HTTPError as err:
            try:
                body = err.read(MAX_RESPONSE_BYTES)
            except Exception:  # noqa: BLE001 - the status is what matters here
                body = b""
            return err.code, err.headers, body
        except (urllib.error.URLError, OSError, http.client.HTTPException) as err:
            raise SeewoError("network", f"network error: {type(err).__name__}: {err}") from err

    @staticmethod
    def _json_reply(status: int, raw: bytes, what: str) -> dict:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise SeewoError("protocol", f"{what}: non-JSON reply (HTTP {status})", http_status=status, body=snippet(raw)) from None
        if not isinstance(payload, dict):
            raise SeewoError("protocol", f"{what}: unexpected reply structure", http_status=status, body=snippet(raw))
        return payload

    @staticmethod
    def _raise_api_status(status: int, raw: bytes) -> None:
        """API host semantics: 401/403 mean the session token was rejected."""
        if status in (401, 403):
            raise SeewoError("auth", f"HTTP {status}: session rejected", http_status=status, body=snippet(raw))
        if not 200 <= status < 300:
            raise SeewoError("http", f"HTTP {status}", http_status=status, body=snippet(raw))

    # -- public API ----------------------------------------------------------------
    def call(self, action: str, params: dict, cookie_header: str) -> dict:
        """Run one ``apis.json`` action and return the decoded payload."""
        url = f"{self.base_url}/class/apis.json?action={urllib.parse.quote(action, safe='')}"
        status, _, raw = self._send(
            url,
            json_bytes({"action": action, "params": params}),
            {"Content-Type": "application/json; charset=utf-8", "Cookie": cookie_header},
        )
        self._raise_api_status(status, raw)
        payload = decode_sc_data(self._json_reply(status, raw, action))
        code = payload.get("code")
        if code and code != "000000":
            raise SeewoError(
                "api",
                f"API code {code}: {payload.get('message')}",
                api_code=code,
                api_status=payload.get("statusCode"),
            )
        if "statusCode" in payload and payload["statusCode"] != 200:
            raise SeewoError(
                "api",
                f"API statusCode {payload['statusCode']}: {payload.get('message')}",
                api_code=code,
                api_status=payload["statusCode"],
            )
        return payload

    def get_client_ip(self) -> str:
        """``GET /class/getIp``: the public address the upload policy is bound to."""
        status, _, raw = self._send(f"{self.base_url}/class/getIp", None, {}, method="GET")
        if not 200 <= status < 300:
            raise SeewoError("http", f"/class/getIp returned HTTP {status}", http_status=status, body=snippet(raw))
        address = self._json_reply(status, raw, "/class/getIp").get("data")
        if not isinstance(address, str) or not address:
            raise SeewoError("protocol", "no client address in /class/getIp reply", http_status=status)
        return address

    def renew_cookie(self, token: str) -> list[tuple[str, str]]:
        """``POST /class/x-cookie`` with the token; returns the cookies it sets.

        Fallback for a WAF challenge: the mini-program does this on every launch.
        """
        status, headers, raw = self._send(
            f"{self.base_url}/class/x-cookie",
            json_bytes({"accessToken": token, "maxAge": COOKIE_MAX_AGE_MS}),
            {"Content-Type": "application/json; charset=utf-8"},
        )
        if status in (401, 403):
            raise SeewoError("auth", f"HTTP {status}: token rejected", http_status=status, body=snippet(raw))
        if status != 200:
            raise SeewoError("http", f"HTTP {status}", http_status=status, body=snippet(raw))
        return [parse_set_cookie(h) for h in (headers.get_all("Set-Cookie") or [])]

    def upload_image(self, file_bytes: bytes, filename: str, mime: str, client_uid: str, cookie_header: str) -> dict:
        """Upload one image to the private storage and return its resource handle."""
        client_ip = self.get_client_ip()
        policy = self.call(
            ACTION_UPLOAD_POLICY,
            {"clientId": client_uid, "clientIp": client_ip, "requestId": uuid.uuid4().hex, "isQuickPolicy": False},
            cookie_header,
        )
        data = policy.get("data")
        result = data.get("policyResult") if isinstance(data, dict) else None
        if not isinstance(result, dict) or not isinstance(result.get("uploadUrl"), str):
            raise SeewoError("protocol", "upload policy response is incomplete")
        upload_url = result["uploadUrl"]
        if not upload_url.startswith("https://"):
            raise SeewoError("protocol", "upload policy returned a non-HTTPS URL")
        fields = result.get("formFields") or []
        if not isinstance(fields, list):
            raise SeewoError("protocol", "upload policy fields are malformed")

        body, content_type = build_upload_multipart(
            fields, file_bytes, upload_filename(filename, ".png" if mime == "image/png" else ".jpg"), mime
        )
        status, _, raw = self._send(upload_url, body, {"Content-Type": content_type})
        # A 403 from the storage host means a bad policy, not a dead session.
        if not 200 <= status < 300:
            raise SeewoError("http", f"storage returned HTTP {status}", http_status=status, body=snippet(raw))
        uploaded = self._json_reply(status, raw, "storage upload").get("data")
        if not isinstance(uploaded, dict) or not uploaded.get("downloadUrl") or not uploaded.get("fileKey"):
            raise SeewoError("protocol", "storage reply is incomplete", http_status=status, body=snippet(raw))
        return {
            "downloadUrl": str(uploaded["downloadUrl"]),
            "fileKey": str(uploaded["fileKey"]),
            "appId": UPLOAD_APP_ID,
        }
