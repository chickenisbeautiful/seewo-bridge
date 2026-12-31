"""Business logic: session lifecycle, health probing, reading notes, sending notes."""

from __future__ import annotations

import logging
import threading
import time

from . import __version__
from .notes import DEFAULT_PAGE_SIZE, card_config, clamp_pagination, infer_child_name, infer_context, summarize_page
from .seewo import (
    ACTION_NOTES,
    ACTION_SEND_NOTE,
    EMOJI_ID_RE,
    MAX_CARD_TEXT_LENGTH,
    MAX_TEXT_LENGTH,
    SeewoClient,
    SeewoError,
    detect_image,
)
from .session import Session, SessionStore, now_ms

log = logging.getLogger("seewo_bridge.service")

STATE_NO_SESSION = "no_session"
STATE_STARTING = "starting"
STATE_OK = "ok"
STATE_NEEDS_RELOGIN = "needs_relogin"
STATE_ERROR = "error"

STATE_TEXT = {
    STATE_NO_SESSION: "no session yet - start the Windows login tool to push one",
    STATE_STARTING: "a session was just stored and is being verified",
    STATE_OK: "session works",
    STATE_NEEDS_RELOGIN: "the token was rejected - open the Seewo mini-program in WeChat to sign in again",
    STATE_ERROR: "the last request failed for a transient reason (network or server); it is retried automatically",
}

SEND_KINDS = ("text", "emoji", "image", "card")
WAF_COOKIE_TTL = 25 * 60.0  # the WAF tracking cookie lives 30 minutes


class InvalidInput(ValueError):
    """The caller sent something that cannot be used."""


class NotAllowed(PermissionError):
    """The action is switched off or was not explicitly confirmed."""


class RateLimited(Exception):
    """Too many sends in a row."""


class NoSession(RuntimeError):
    """No session has been pushed yet."""


class BridgeService:
    def __init__(
        self,
        store: SessionStore,
        client: SeewoClient,
        *,
        allow_send: bool = False,
        probe_interval: int = 600,
        send_min_interval: float = 2.0,
        max_image_bytes: int = 20 * 1024 * 1024,
        cache_ttl: float = 15.0,
    ):
        self.store = store
        self.client = client
        self.allow_send = bool(allow_send)
        self.probe_interval = max(30, int(probe_interval))
        self.send_min_interval = float(send_min_interval)
        self.max_image_bytes = int(max_image_bytes)
        self.cache_ttl = float(cache_ttl)

        self._lock = threading.RLock()
        self._probe_gate = threading.Lock()
        self._state = STATE_NO_SESSION
        self._last_probe_at: int | None = None
        self._last_ok_at: int | None = None
        self._last_error: dict | None = None
        self._failures = 0
        self._last_login_tool_contact: int | None = None
        self._last_send_monotonic = 0.0
        self._cache: dict[tuple[int, int], tuple[float, dict]] = {}
        self._waf_cookies: tuple[float, list[tuple[str, str]]] | None = None
        self._child_name = ""  # inferred from the notes, never stored on disk
        self._up_since = now_ms()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- lifecycle -----------------------------------------------------------------
    def start(self) -> None:
        if self.store.get() is not None:
            self._state = STATE_STARTING
        self._thread = threading.Thread(target=self._loop, name="seewo-probe", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=10)

    def _loop(self) -> None:
        while not self._stop.wait(1.0):
            try:
                with self._lock:
                    due = self._next_probe_at_locked()
                if self.store.get() is not None and due is not None and now_ms() >= due:
                    self.probe()
            except Exception:  # noqa: BLE001 - the loop must survive anything
                log.exception("probe loop error")

    # -- session intake ------------------------------------------------------------
    def accept_session(self, payload) -> tuple[bool, dict]:
        """Store a session pushed by the login tool. Returns (changed, status)."""
        candidate = Session.from_payload(payload)
        if not candidate.synced_at_ms:
            candidate.synced_at_ms = now_ms()
        with self._lock:
            self._last_login_tool_contact = now_ms()
            current = self.store.get()
            if current is not None and current.fingerprint == candidate.fingerprint:
                return False, self._status_locked()
        self.store.set(candidate)
        with self._lock:
            self._cache.clear()
            self._last_error = None
            self._child_name = ""  # a different session may belong to a different child
            self._state = STATE_STARTING
        log.info("session accepted from %s (parent %s…, child %s…)", candidate.source or "unknown tool",
                 candidate.parent_uid[:6], candidate.child_uid[:6])
        return True, self.probe()

    def clear_session(self) -> dict:
        self.store.clear()
        with self._lock:
            self._cache.clear()
            self._state = STATE_NO_SESSION
            self._last_error = None
            self._child_name = ""
            self._last_ok_at = None
            self._last_probe_at = None
        log.info("session cleared")
        return self.status()

    # -- probing -------------------------------------------------------------------
    def probe(self) -> dict:
        """One lightweight page read (bodies discarded) to verify the session and refresh the child name."""
        with self._probe_gate:
            session = self.store.get()
            if session is None:
                with self._lock:
                    self._state = STATE_NO_SESSION
                return self.status()
            started = now_ms()
            with self._lock:
                self._last_probe_at = started
            try:
                payload = self._call_api(session, ACTION_NOTES, {"start": 1, "pageSize": DEFAULT_PAGE_SIZE, "parentUid": session.parent_uid, "childUid": session.child_uid})
            except SeewoError as err:
                self._record_error(err)
                log.warning("probe failed (%s): %s", err.kind, err.message)
            else:
                self._observe_child_name(payload, session.parent_uid)
                with self._lock:
                    self._last_ok_at = started
                    self._last_error = None
                    self._failures = 0
                    self._state = STATE_OK
                log.info("probe ok")
        return self.status()

    def _observe_child_name(self, payload: dict, parent_uid: str) -> None:
        """Remember the child's name inferred from the messages (log nothing personal)."""
        name = infer_child_name(payload, parent_uid)
        if not name:
            return
        with self._lock:
            if self._child_name != name:
                self._child_name = name
                log.info("child name identified from the messages")

    def _next_probe_at_locked(self) -> int | None:
        if self._last_probe_at is None:
            return 0 if self.store.get() is not None else None
        if self._state == STATE_OK:
            return self._last_probe_at + self.probe_interval * 1000
        if self._state == STATE_NEEDS_RELOGIN:
            return self._last_probe_at + min(self.probe_interval, 600) * 1000
        return self._last_probe_at + min(self.probe_interval, 60) * 1000

    def _record_error(self, err: SeewoError) -> None:
        with self._lock:
            self._last_error = {**err.to_dict(), "at": now_ms()}
            self._failures += 1
            self._state = STATE_NEEDS_RELOGIN if err.kind == "auth" else STATE_ERROR

    # --status ---------------------------------------------------------------------
    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def status(self) -> dict:
        with self._lock:
            return self._status_locked()

    def _status_locked(self) -> dict:
        session = self.store.get()
        now = now_ms()
        return {
            "service": "seewo-bridge",
            "version": __version__,
            "now": now,
            "upSince": self._up_since,
            "state": self._state,
            "stateText": STATE_TEXT.get(self._state, self._state),
            "hasSession": session is not None,
            "parentUid": session.parent_uid if session else None,
            "childUid": session.child_uid if session else None,
            "childName": self._child_name or None,
            "schoolUid": session.school_uid if (session and session.school_uid) else None,
            "classUid": session.class_uid if (session and session.class_uid) else None,
            "localCookieExpiresAt": session.expires_at_ms if session else None,
            "syncedAt": (session.synced_at_ms or None) if session else None,
            "lastLoginToolContactAt": self._last_login_tool_contact,
            "lastProbeAt": self._last_probe_at,
            "lastOkAt": self._last_ok_at,
            "lastError": dict(self._last_error) if self._last_error else None,
            "nextProbeAt": self._next_probe_at_locked() if session else None,
            "consecutiveFailures": self._failures,
            "allowSend": self.allow_send,
            "maxTextLength": MAX_TEXT_LENGTH,
            "maxImageBytes": self.max_image_bytes,
        }

    # -- talking to Seewo ---------------------------------------------------------
    def _cookie_header(self, session: Session, waf_cookies: list[tuple[str, str]] | None = None) -> str:
        now = now_ms()
        parts = [f"x-auth-token={session.token}"]
        for cookie in session.cookies:
            expires = cookie.get("expiresAtMs")
            if expires is not None and expires <= now:
                continue
            parts.append(f"{cookie['name']}={cookie['value']}")
        for name, value in waf_cookies or []:
            if name.lower() != "x-auth-token":
                parts.append(f"{name}={value}")
        return "; ".join(parts)

    def _call_api(self, session: Session, action: str, params: dict) -> dict:
        """Call the API with the stored cookies; on a WAF-like page, refresh WAF cookies and retry once."""
        with self._lock:
            waf = self._waf_cookies
        waf_cookies = waf[1] if waf and time.monotonic() - waf[0] < WAF_COOKIE_TTL else None
        try:
            return self.client.call(action, params, self._cookie_header(session, waf_cookies))
        except SeewoError as err:
            if err.kind != "protocol" or waf_cookies is not None:
                raise
            log.warning("non-JSON reply from the API (%s); refreshing WAF cookies and retrying once", err.message)
            fresh = self.client.renew_cookie(session.token)
            if not fresh:
                raise
            with self._lock:
                self._waf_cookies = (time.monotonic(), fresh)
            return self.client.call(action, params, self._cookie_header(session, fresh))

    def _read_page(self, session: Session, page_size: int, page: int) -> dict:
        return self._call_api(
            session,
            ACTION_NOTES,
            {"start": page, "pageSize": page_size, "parentUid": session.parent_uid, "childUid": session.child_uid},
        )

    def read_notes(self, page=None, page_size=None, with_content: bool = False, refresh: bool = False) -> dict:
        size, number = clamp_pagination(page_size, page)
        with_content = _as_bool(with_content)
        session = self._require_session()
        key = (number, size)
        with self._lock:
            cached = None if refresh else self._cache.get(key)
            hit = cached is not None and time.monotonic() - cached[0] <= self.cache_ttl
            payload = cached[1] if hit else None
        if not hit:
            try:
                payload = self._read_page(session, size, number)
            except SeewoError as err:
                self._record_error(err)
                raise
            with self._lock:
                self._cache[key] = (time.monotonic(), payload)
                self._last_ok_at = now_ms()
                self._last_error = None
                self._failures = 0
                self._state = STATE_OK
        self._observe_child_name(payload, session.parent_uid)
        return summarize_page(payload, session.parent_uid, page=number, page_size=size, with_content=with_content, cached=hit,
                              fetched_at=now_ms())

    # -- sending -------------------------------------------------------------------
    def send(self, kind: str, *, allow: bool, **kwargs) -> dict:
        """Send one note. Requires ALLOW_SEND=true on the server and allowSend=true in the request."""
        if kind not in SEND_KINDS:
            raise InvalidInput(f"kind must be one of {', '.join(SEND_KINDS)}")
        session = self._require_session()
        specific, image, card_text = self._validate(kind, kwargs)
        self._authorize_send(allow)

        if image is not None:
            data, filename, mime = image
            try:
                resource = self.client.upload_image(data, filename, mime, session.parent_uid, self._cookie_header(session))
            except SeewoError as err:
                self._record_error(err)
                raise
            uploaded = {"resUrl": resource["downloadUrl"], "resFileKey": resource["fileKey"], "appId": resource["appId"]}
            if kind == "image":
                specific = {"type": 4, **uploaded}
            else:
                specific = {"type": 6, "tips": card_text, "resConfig": card_config(resource["downloadUrl"], card_text), **uploaded}

        school_uid, class_uid = self._context(session)
        params = {
            "senderUid": session.parent_uid,
            "receiverUid": session.child_uid,
            "senderType": "parent",
            "schoolUid": school_uid,
            "classUid": class_uid,
            **specific,
        }
        try:
            self._call_api(session, ACTION_SEND_NOTE, params)
        except SeewoError as err:
            self._record_error(err)
            raise
        with self._lock:
            self._cache.clear()
        log.info("note sent: kind=%s", kind)
        return {"Success": True, "Kind": kind, "Accepted": True, "SentAt": now_ms()}

    def _require_session(self) -> Session:
        session = self.store.get()
        if session is None:
            raise NoSession("no session: start the Windows login tool to push one")
        return session

    def _authorize_send(self, allow: bool) -> None:
        if not self.allow_send:
            raise NotAllowed("sending is switched off on the server (set ALLOW_SEND=true to enable it)")
        if not allow:
            raise NotAllowed("every send must carry allowSend=true")
        with self._lock:
            now = time.monotonic()
            if now - self._last_send_monotonic < self.send_min_interval:
                raise RateLimited(f"please wait {self.send_min_interval:g}s between two sends")
            self._last_send_monotonic = now

    def _context(self, session: Session) -> tuple[str, str]:
        school_uid, class_uid = session.school_uid, session.class_uid
        if not (school_uid and class_uid):
            try:
                inferred_school, inferred_class = infer_context(self._read_page(session, DEFAULT_PAGE_SIZE, 1))
            except SeewoError as err:
                self._record_error(err)
                raise
            school_uid = school_uid or inferred_school or session.default_school_uid
            class_uid = class_uid or inferred_class
        if not (school_uid and class_uid):
            raise InvalidInput(
                "schoolUid/classUid are unknown: no history message carries them and the login tool passed no override"
            )
        return school_uid, class_uid

    @staticmethod
    def _text(value, limit: int, name: str) -> str:
        if not isinstance(value, str):
            raise InvalidInput(f"{name} must be a string")
        if not value.strip():
            raise InvalidInput(f"{name} cannot be empty")
        if len(value) > limit:
            raise InvalidInput(f"{name} cannot exceed {limit} characters")
        if any(ord(ch) < 0x20 and ch not in "\n\t" for ch in value):
            raise InvalidInput(f"{name} contains control characters")
        return value

    def _validate(self, kind: str, kwargs: dict):
        """Validate everything cheap before any network use. Returns (specific, image, card_text)."""
        if kind == "text":
            return {"type": 1, "content": self._text(kwargs.get("text"), MAX_TEXT_LENGTH, "text")}, None, None
        if kind == "emoji":
            emoji_id = kwargs.get("emojiId")
            if not isinstance(emoji_id, str) or not EMOJI_ID_RE.match(emoji_id):
                raise InvalidInput("emojiId must be a number from 1 to 24")
            return {"type": 5, "content": emoji_id}, None, None

        data = kwargs.get("data")
        if not isinstance(data, (bytes, bytearray)):
            raise InvalidInput("an image file is required")
        data = bytes(data)
        filename = kwargs.get("filename") or "image"
        if not isinstance(filename, str):
            raise InvalidInput("filename must be a string")
        if not data:
            raise InvalidInput("the image file is empty")
        if len(data) > self.max_image_bytes:
            raise InvalidInput(f"image cannot exceed {self.max_image_bytes} bytes")
        try:
            mime, _ext = detect_image(data)
        except ValueError as err:
            raise InvalidInput(str(err)) from None
        card_text = self._text(kwargs.get("cardText"), MAX_CARD_TEXT_LENGTH, "cardText") if kind == "card" else None
        return None, (data, filename, mime), card_text


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}
