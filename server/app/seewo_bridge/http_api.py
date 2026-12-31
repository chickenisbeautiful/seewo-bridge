"""HTTP layer: authenticated JSON API, the static dashboard and a health check."""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import socketserver
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import __version__, integrations, onebot_api, openai_api
from .multipart import MultipartError, parse_multipart
from .seewo import SeewoError
from .service import BridgeService, InvalidInput, NoSession, NotAllowed, RateLimited
from .session import InvalidSession
from .settings import SettingsError, SettingsStore
from .integrations import IntegrationError

log = logging.getLogger("seewo_bridge.http")

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
EMOJI_DIR = os.path.join(STATIC_DIR, "emoji")
EMOJI_RE = re.compile(r"^/emoji/([1-9]|1[0-9]|2[0-4])\.png$")
# Labels from the mini-program's own emojiList (id -> text), shown next to each PNG.
EMOJI_LABELS = [
    "OK", "点赞", "加油", "好好学习", "抱抱", "期待哦", "生日快乐", "爱你哟",
    "谢谢", "逢考必过", "太感动了", "收到", "我可以的", "送你花花", "乖巧", "我错了",
    "Biu~", "拜拜", "我方了", "好冷", "妙啊", "晚安", "辛苦了", "问号",
]
ONEBOT_ENDPOINTS = {"/" + action for action in onebot_api.ACTIONS}
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
CSP = (
    "default-src 'self'; img-src 'self' https: data:; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; referrer no-referrer"
)
ALLOWED_METHODS = {
    "/api/status": "GET",
    "/api/messages": "GET",
    "/api/session": "POST, DELETE",
    "/api/probe": "POST",
    "/api/send": "POST",
    "/api/emoji": "GET",
    "/api/settings": "GET, POST",
    "/api/settings/test/ai": "POST",
    "/api/settings/test/onebot": "POST",
    "/api/ai/generate": "POST",
    "/api/onebot/report": "POST",
}
# OpenAI-compatible surface: a separate namespace on the same port. The /api/*
# primitives (and therefore the OneBot v11 channel built on them) stay untouched.
OPENAI_METHODS = {
    "/v1/models": "GET, HEAD",
    "/v1/chat/completions": "POST",
}
TRUE_WORDS = {"1", "true", "yes", "on"}
_BEARER_RE = re.compile(r"^Bearer\s+(\S+)$", re.IGNORECASE)
DRAIN_LIMIT = 4 * 1024 * 1024
# Exceptions the service raises on purpose; anything else is a bug and is logged with its traceback.
SERVICE_ERRORS = (InvalidSession, InvalidInput, ValueError, NotAllowed, RateLimited, NoSession, SeewoError, OSError)


class ApiError(Exception):
    """An error with an HTTP status, a short machine code and a human message."""

    def __init__(self, status: int, code: str, message: str, *, headers: dict | None = None, detail=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}
        self.detail = detail


def _as_bool(value) -> bool:
    return str(value if value is not None else "").strip().lower() in TRUE_WORDS


def _single(query: dict, name: str):
    values = query.get(name)
    return values[0] if values else None


def _call(function, *args, **kwargs):
    """Call a service method and translate the errors it raises on purpose."""
    try:
        return function(*args, **kwargs)
    except SERVICE_ERRORS as err:
        if isinstance(err, InvalidSession):
            raise ApiError(400, "invalid_session", str(err)) from err
        if isinstance(err, (InvalidInput, ValueError)):
            raise ApiError(400, "invalid_request", str(err)) from err
        if isinstance(err, NotAllowed):
            raise ApiError(403, "not_allowed", str(err)) from err
        if isinstance(err, RateLimited):
            raise ApiError(429, "rate_limited", str(err), headers={"Retry-After": "2"}) from err
        if isinstance(err, NoSession):
            raise ApiError(409, "no_session", str(err)) from err
        if isinstance(err, SeewoError):
            return_code = "seewo_auth" if err.kind == "auth" else "seewo_error"
            status = 504 if err.kind == "network" else 502
            raise ApiError(status, return_code, f"Seewo request failed: {err.message}", detail=err.to_dict()) from err
        raise ApiError(500, "storage_error", "the session could not be written to the data directory") from err


def _require_settings(settings) -> SettingsStore:
    if settings is None:
        raise ApiError(503, "settings_unavailable", "integration settings are not available on this server")
    return settings


def _call_settings(settings, payload) -> dict:
    store = _require_settings(settings)
    try:
        return store.update(payload)
    except SettingsError as err:
        raise ApiError(400, "invalid_request", str(err)) from None


def _integration_error(err: IntegrationError) -> ApiError:
    status = 400 if err.kind in ("config", "protocol") else 502
    return ApiError(status, "integration_error", err.message)


class BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        """A client dropping a keep-alive connection is not a server error.

        socketserver's default prints a full traceback to stderr for every such
        disconnect, which drowns the real logs (for example when a browser
        cancels a request). Keep one short line, and the traceback at DEBUG.
        """
        log.warning("client connection error from %s: %s", client_address, sys.exc_info()[1])
        log.debug("traceback for the client connection error", exc_info=True)

    def __init__(self, address: tuple[str, int], *, service: BridgeService, access_key: str, max_json_bytes: int, max_body_bytes: int,
                 settings: SettingsStore | None = None):
        super().__init__(address, RequestHandler)
        self.bridge_service = service
        self.settings = settings
        self.bridge_key = access_key.encode("utf-8")
        self.max_json_bytes = max_json_bytes
        self.max_body_bytes = max_body_bytes
        self.static: dict[str, tuple[bytes, str]] = {}
        for route, (filename, mime) in STATIC_FILES.items():
            path = os.path.join(STATIC_DIR, filename)
            try:
                with open(path, "rb") as handle:
                    self.static[route] = (handle.read(), mime)
            except OSError as err:
                raise RuntimeError(f"static asset missing: {path}") from err
        self.emoji: dict[str, bytes] = {}
        for index in range(1, len(EMOJI_LABELS) + 1):
            path = os.path.join(EMOJI_DIR, f"{index}.png")
            try:
                with open(path, "rb") as handle:
                    self.emoji[str(index)] = handle.read()
            except OSError:
                log.warning("emoji asset missing: %s", path)

    def server_bind(self) -> None:
        # http.server would run socket.getfqdn() here, which can stall for seconds on a
        # machine without reverse DNS; the server name is not used in any reply.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "seewo-bridge/" + __version__
    sys_version = ""  # do not advertise the Python version
    protocol_version = "HTTP/1.1"
    timeout = 60
    server: BridgeHTTPServer

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        self._handle("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle("DELETE")

    # -- plumbing ------------------------------------------------------------------
    def _handle(self, method: str) -> None:
        self._head_only = method == "HEAD"
        self._replied = False
        try:
            self._error_style = "api"
            self._route(method)
        except ApiError as err:
            if self._error_style == "openai":
                payload = openai_api.error_payload(err.code, err.message, err.status)
            else:
                payload = {"error": {"code": err.code, "message": err.message}}
                if err.detail is not None:
                    payload["error"]["detail"] = err.detail
            if not self._replied:
                extra = dict(err.headers)
                if err.status == 401:
                    extra["WWW-Authenticate"] = 'Bearer realm="seewo-bridge"'
                self._send_json(err.status, payload, extra)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:  # noqa: BLE001
            log.exception("unhandled error serving %s %s", method, self.path)
            self.close_connection = True
            if not self._replied:
                try:
                    self._send_json(500, {"error": {"code": "internal_error", "message": "unexpected server error"}})
                except OSError:
                    pass

    def _route(self, method: str) -> None:
        url = urlsplit(self.path)
        path = url.path
        if method in ("GET", "HEAD") and path == "/healthz":
            return self._send_json(200, {"ok": True, "state": self.server.bridge_service.state, "version": __version__})
        emoji = EMOJI_RE.match(path)
        if emoji and method in ("GET", "HEAD"):
            return self._send_emoji(emoji.group(1))
        if method in ("GET", "HEAD") and path in self.server.static:
            return self._send_static(path)
        query = parse_qs(url.query, keep_blank_values=True)
        if path.startswith("/v1/"):
            self._error_style = "openai"
            return self._handle_openai(method, path)
        if path in ONEBOT_ENDPOINTS:
            return self._handle_onebot(method, path)
        if not path.startswith("/api/"):
            raise ApiError(404, "not_found", "unknown path")
        if method not in ALLOWED_METHODS.get(path, "").split(", "):
            if path in ALLOWED_METHODS:
                raise ApiError(405, "method_not_allowed", f"{path} only accepts {ALLOWED_METHODS[path]}", headers={"Allow": ALLOWED_METHODS[path]})
            raise ApiError(404, "not_found", "unknown API path")

        self._check_auth()
        service = self.server.bridge_service
        if path == "/api/status":
            return self._send_json(200, service.status())
        if path == "/api/messages":
            result = _call(service.read_notes, page=_single(query, "page"), page_size=_single(query, "pageSize"),
                           with_content=_as_bool(_single(query, "content")), refresh=_as_bool(_single(query, "refresh")))
            return self._send_json(200, result)
        if path == "/api/session":
            if method == "DELETE":
                return self._send_json(200, {"Success": True, "Status": _call(service.clear_session)})
            payload = self._read_json()
            changed, status = _call(service.accept_session, payload)
            return self._send_json(200, {"Success": True, "Changed": changed, "Status": status})
        if path == "/api/probe":
            return self._send_json(200, {"Success": True, "Status": _call(service.probe)})
        if path == "/api/emoji":
            return self._send_json(200, {"Emojis": [
                {"Id": index, "Text": EMOJI_LABELS[index - 1], "Url": f"/emoji/{index}.png"}
                for index in range(1, len(EMOJI_LABELS) + 1)
            ]})
        if path == "/api/settings":
            if method == "POST":
                return self._send_json(200, {"Success": True, "Settings": _call_settings(self.server.settings, self._read_json())})
            return self._send_json(200, _require_settings(self.server.settings).view())
        if path in ("/api/settings/test/ai", "/api/settings/test/onebot"):
            return self._handle_settings_test(path)
        if path == "/api/ai/generate":
            return self._handle_ai_generate()
        if path == "/api/onebot/report":
            return self._handle_onebot_report()
        return self._send_json(200, self._handle_send())

    def _handle_onebot(self, method: str, path: str) -> None:
        """Inbound OneBot v11 HTTP API; ACCESS_KEY is the OneBot access token."""
        if method not in ("GET", "POST"):
            raise ApiError(405, "method_not_allowed", "OneBot v11 actions accept GET or POST", headers={"Allow": "GET, POST"})
        self._check_auth()
        params = {}
        if method == "POST" and (self.headers.get("Content-Length") or "0") != "0":
            payload = self._read_json()
            if isinstance(payload, dict):
                params = payload
        return self._send_json(200, onebot_api.handle(self.server.bridge_service, path[1:], params))

    def _handle_settings_test(self, path: str) -> None:
        which = "ai" if path.endswith("/ai") else "onebot"
        store = _require_settings(self.server.settings)
        settings = store.get()
        try:
            result = integrations.ai_test(settings) if which == "ai" else integrations.onebot_test(settings)
        except IntegrationError as err:
            store.note_test(which, {"ok": False, "kind": err.kind, "error": err.message})
            raise _integration_error(err) from None
        store.note_test(which, result)
        return self._send_json(200, {"Success": True, "Result": result})

    def _handle_ai_generate(self) -> None:
        """Generate a suggested reply (never sends it) from the recent notes."""
        settings = _require_settings(self.server.settings).get()
        page = _call(self.server.bridge_service.read_notes, with_content=True)
        messages = integrations.build_reply_prompt(self.server.bridge_service.status(), page, settings["ai"]["systemPrompt"])
        try:
            text = integrations.ai_complete(settings, messages)
        except IntegrationError as err:
            raise _integration_error(err) from None
        return self._send_json(200, {"Success": True, "Text": text[:integrations.MAX_REPLY_CHARS], "Model": settings["ai"]["model"]})

    def _handle_onebot_report(self) -> None:
        """Explicitly push the newest child message to the configured OneBot."""
        store = _require_settings(self.server.settings)
        settings = store.get()
        if not settings["onebot"]["reportEnabled"]:
            raise ApiError(403, "not_allowed", "OneBot reporting is switched off")
        page = _call(self.server.bridge_service.read_notes, with_content=True, refresh=True)
        # Notes pages are chronological (oldest -> newest); report the newest child text.
        row = next((item for item in reversed(page["Messages"]) if not item.get("IsOwn") and item.get("Content")), None)
        if row is None:
            raise ApiError(409, "no_message", "there is no child message with text to report")
        status = self.server.bridge_service.status()
        text = f"[希沃留言] {status.get('childName') or '孩子'}：{row['Content']}"[:500]
        try:
            result = integrations.onebot_report(settings, text, child_name=status.get("childName") or "")
        except IntegrationError as err:
            store.note_report({"ok": False, "error": err.message})
            raise _integration_error(err) from None
        store.note_report({"ok": True, "characters": len(text)})
        return self._send_json(200, {"Success": True, "Result": result, "Characters": len(text)})

    def _handle_openai(self, method: str, path: str) -> None:
        """OpenAI-compatible endpoints: /v1/models and /v1/chat/completions."""
        if path not in OPENAI_METHODS:
            raise ApiError(404, "not_found", f"unknown OpenAI-compatible path: {path}")
        allowed = OPENAI_METHODS[path]
        if method not in allowed.split(", "):
            raise ApiError(405, "method_not_allowed", f"{path} only accepts {allowed}", headers={"Allow": allowed})
        self._check_auth()
        if path == "/v1/models":
            return self._send_json(200, openai_api.models())

        payload = self._read_json()
        try:
            request = openai_api.parse_request(payload)
        except openai_api.ChatError as err:
            raise ApiError(400, "invalid_request", str(err)) from None
        service = self.server.bridge_service
        sent = None
        if request.send:
            if not request.outgoing:
                raise ApiError(400, "invalid_request", "seewo_send needs a non-empty user message as the note text")
            sent = _call(service.send, "text", allow=True, text=request.outgoing)
        page = _call(service.read_notes, page_size=request.page_size, with_content=request.with_content,
                     refresh=request.refresh)
        status = service.status()
        if request.stream:
            return self._send_sse(openai_api.stream_events(request, status, page, sent))
        return self._send_json(200, openai_api.completion(request, status, page, sent))

    def _handle_send(self) -> dict:
        service = self.server.bridge_service
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type == "application/json":
            payload = self._read_json()
            if not isinstance(payload, dict):
                raise ApiError(400, "invalid_request", "body must be a JSON object")
            kind = payload.get("type")
            if kind not in ("text", "emoji"):
                raise ApiError(400, "invalid_request",
                               "JSON sends support type=text or type=emoji; images and cards use multipart/form-data")
            return _call(service.send, kind, allow=_as_bool(payload.get("allowSend")), text=payload.get("text"),
                         emojiId=payload.get("emojiId"))

        if content_type == "multipart/form-data":
            length = self._content_length()
            if length > self.server.max_body_bytes:
                self._reject_body(length, self.server.max_body_bytes)
            body = self._read_exact(length)
            try:
                fields, files = parse_multipart(body, self.headers.get("Content-Type"))
            except MultipartError as err:
                raise ApiError(400, "invalid_request", f"malformed multipart body: {err}") from None
            kind = fields.get("type")
            if kind not in ("image", "card"):
                raise ApiError(400, "invalid_request", "multipart sends need type=image or type=card")
            upload = next((item for item in files if item["name"] == "file"), None)
            if upload is None:
                raise ApiError(400, "invalid_request", "the multipart body needs a file part named file")
            return _call(service.send, kind, allow=_as_bool(fields.get("allowSend")), data=upload["data"],
                         filename=upload["filename"] or "image", cardText=fields.get("cardText"))

        raise ApiError(415, "unsupported_media_type", "use application/json or multipart/form-data")

    def _check_auth(self) -> None:
        header = self.headers.get("Authorization") or ""
        match = _BEARER_RE.match(header.strip())
        if not match or not hmac.compare_digest(self.server.bridge_key, match.group(1).encode("utf-8")):
            raise ApiError(401, "unauthorized", "a Bearer access key is required (ACCESS_KEY of this service)")

    # -- body / reply helpers ------------------------------------------------------
    def _content_length(self) -> int:
        raw = self.headers.get("Content-Length")
        if raw is None:
            self.close_connection = True
            raise ApiError(411, "length_required", "Content-Length is required")
        try:
            length = int(raw)
        except ValueError:
            length = -1
        if length < 0:
            self.close_connection = True
            raise ApiError(400, "invalid_request", "bad Content-Length")
        return length

    def _reject_body(self, length: int, limit: int) -> None:
        """Refuse a body that is too large.

        Up to a few MB the body is read and discarded first, so the client can
        still read the 413 reply instead of seeing a connection reset; larger
        bodies are cut off and the connection is closed.
        """
        if length <= DRAIN_LIMIT:
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 1 << 20))
                if not chunk:
                    break
                remaining -= len(chunk)
        else:
            self.close_connection = True
        raise ApiError(413, "payload_too_large", f"body exceeds {limit} bytes")

    def _read_exact(self, length: int) -> bytes:
        parts = []
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 1 << 20))
            if not chunk:
                self.close_connection = True
                raise ApiError(400, "truncated_body", "the request body ended early")
            parts.append(chunk)
            remaining -= len(chunk)
        return b"".join(parts)

    def _read_json(self):
        length = self._content_length()
        if length > self.server.max_json_bytes:
            self._reject_body(length, self.server.max_json_bytes)
        body = self._read_exact(length)
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "invalid_json", "body is not valid UTF-8 JSON") from None

    def _send_static(self, route: str) -> None:
        data, mime = self.server.static[route]
        headers = {"Content-Type": mime, "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"}
        if mime.startswith("text/html"):
            headers["Content-Security-Policy"] = CSP
            headers["Referrer-Policy"] = "no-referrer"
        self._reply(200, data, headers)

    def _send_emoji(self, index: str) -> None:
        data = self.server.emoji.get(index)
        if data is None:
            raise ApiError(404, "not_found", "emoji asset is missing")
        self._reply(200, data, {
            "Content-Type": "image/png",
            "Cache-Control": "public, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        })

    def _send_json(self, status: int, payload, extra_headers: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._reply(status, body, {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            **(extra_headers or {}),
        })

    def _send_sse(self, events: list[bytes]) -> None:
        """Write real chunked SSE; OpenAI SDKs parse each ``data:`` event as a chunk."""
        self.send_response(200)
        for name, value in {
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Accel-Buffering": "no",
            "Transfer-Encoding": "chunked",
        }.items():
            self.send_header(name, value)
        self.end_headers()
        self._replied = True
        try:
            for event in events:
                self.wfile.write(f"{len(event):X}\r\n".encode("ascii") + event + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        log.info("%s %s -> 200 (stream)", self.command, self.path.split("?", 1)[0])

    def _reply(self, status: int, body: bytes, headers: dict) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not self._head_only:
            self.wfile.write(body)
        self._replied = True
        log.info("%s %s -> %d", self.command, self.path.split("?", 1)[0], status)

    # -- logging -------------------------------------------------------------------
    def log_error(self, format, *args):  # noqa: A002 - http.server signature
        log.debug("http client error: " + format, *args)

    def log_message(self, format, *args):  # noqa: A002
        log.debug("http: " + format, *args)

    def version_string(self) -> str:
        return self.server_version


def make_server(config, service: BridgeService, settings: SettingsStore | None = None) -> BridgeHTTPServer:
    return BridgeHTTPServer(
        (config.host, config.port),
        service=service,
        settings=settings,
        access_key=config.access_key,
        max_json_bytes=config.max_json_bytes,
        max_body_bytes=config.max_body_bytes,
    )
