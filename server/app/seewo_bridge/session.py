"""Session model, validation and encrypted storage."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field

from . import vault

log = logging.getLogger("seewo_bridge.session")

SCHEMA = 1
SCHEMA_VERSION = 1
_TOKEN_NAME = "x-auth-token"

_UID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z/=]{1,1024}$")
_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,128}$")
_SAFE_VALUE_RE = re.compile(r"^[\x20-\x3A\x3C-\x7E]{0,4096}$")  # printable ASCII without ';' and DEL
MAX_COOKIES = 50


class InvalidSession(ValueError):
    """A pushed session payload is malformed."""


def now_ms() -> int:
    """Current time as Unix milliseconds (the unit the Seewo API uses)."""
    return time.time_ns() // 1_000_000


def _uid(value, name: str, *, allow_empty: bool = False) -> str:
    if value is None or value == "":
        if allow_empty:
            return ""
        raise InvalidSession(f"{name} is required")
    if not isinstance(value, str) or not _UID_RE.match(value):
        raise InvalidSession(f"{name} must be a short identifier without spaces (got {type(value).__name__})")
    return value


def _token(value) -> str:
    if not isinstance(value, str) or not _TOKEN_RE.match(value):
        raise InvalidSession("token must be a non-empty ASCII string without spaces or separators")
    return value


def _ms(value, name: str, *, default=None):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidSession(f"{name} must be an integer (Unix milliseconds)")
    return value


def _cookies(value) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise InvalidSession("cookies must be a list")
    result = []
    for entry in value[:MAX_COOKIES]:
        if not isinstance(entry, dict):
            raise InvalidSession("each cookie must be an object with name, value and optional expiresAtMs")
        name, raw_value = entry.get("name"), entry.get("value")
        if not isinstance(name, str) or not _COOKIE_NAME_RE.match(name):
            raise InvalidSession("cookie name is invalid")
        if not isinstance(raw_value, str) or not _SAFE_VALUE_RE.match(raw_value):
            raise InvalidSession(f"cookie value of {name} is invalid")
        if name.lower() == _TOKEN_NAME:
            continue  # the live token is always injected by the service itself
        result.append({"name": name, "value": raw_value, "expiresAtMs": _ms(entry.get("expiresAtMs"), f"cookie {name} expiresAtMs")})
    return result


@dataclass
class Session:
    """One parent <-> child pair plus the credentials to act as that parent."""

    token: str
    parent_uid: str
    child_uid: str
    default_school_uid: str = ""
    school_uid: str = ""  # explicit override, else inferred from the message history
    class_uid: str = ""
    cookies: list[dict] = field(default_factory=list)
    expires_at_ms: int | None = None
    synced_at_ms: int = 0
    source: str = ""

    def __post_init__(self) -> None:
        self.token = _token(self.token)
        self.parent_uid = _uid(self.parent_uid, "parentUid")
        self.child_uid = _uid(self.child_uid, "childUid")
        self.default_school_uid = _uid(self.default_school_uid, "defaultSchoolUid", allow_empty=True)
        self.school_uid = _uid(self.school_uid, "schoolUid", allow_empty=True)
        self.class_uid = _uid(self.class_uid, "classUid", allow_empty=True)
        self.cookies = _cookies(self.cookies)
        self.expires_at_ms = _ms(self.expires_at_ms, "expiresAtMs")
        self.synced_at_ms = _ms(self.synced_at_ms, "syncedAtMs", default=0)
        # free-text label from the login tool: keep it short and log-safe
        self.source = "".join(ch if ch.isprintable() else "_" for ch in str(self.source or ""))[:64]

    @classmethod
    def from_payload(cls, payload) -> "Session":
        if not isinstance(payload, dict):
            raise InvalidSession("body must be a JSON object")
        schema = payload.get("schema", SCHEMA)
        if schema != SCHEMA:
            raise InvalidSession(f"unsupported schema {schema!r} (this service speaks schema {SCHEMA})")
        if not isinstance(payload.get("token"), str) or not payload["token"].strip():
            raise InvalidSession("token is required")
        try:
            return cls(
                token=payload["token"],
                parent_uid=payload.get("parentUid"),
                child_uid=payload.get("childUid"),
                default_school_uid=payload.get("defaultSchoolUid") or "",
                school_uid=payload.get("schoolUid") or "",
                class_uid=payload.get("classUid") or "",
                cookies=payload.get("cookies") or [],
                expires_at_ms=payload.get("expiresAtMs"),
                synced_at_ms=payload.get("syncedAtMs") or 0,
                source=payload.get("source") or "",
            )
        except InvalidSession as err:
            raise InvalidSession(str(err)) from None

    def to_dict(self) -> dict:
        return {
            "schema": SCHEMA_VERSION,
            "token": self.token,
            "parentUid": self.parent_uid,
            "childUid": self.child_uid,
            "defaultSchoolUid": self.default_school_uid,
            "schoolUid": self.school_uid,
            "classUid": self.class_uid,
            "cookies": self.cookies,
            "expiresAtMs": self.expires_at_ms,
            "syncedAtMs": self.synced_at_ms,
            "source": self.source,
        }

    @property
    def fingerprint(self) -> str:
        """Changes whenever anything that matters for requests changes (not heartbeat fields)."""
        material = json.dumps(
            [self.token, self.parent_uid, self.child_uid, self.default_school_uid, self.school_uid, self.class_uid, self.cookies],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def clone(self) -> "Session":
        return copy.deepcopy(self)


class SessionStore:
    """Keeps the current session in memory and sealed on disk."""

    def __init__(self, directory: str, key: bytes, filename: str = "session.seal"):
        self._path = os.path.join(directory, filename)
        self._key = key
        self._lock = threading.RLock()
        self._session: Session | None = None

    def load(self) -> Session | None:
        blob = vault.read_bytes(self._path)
        with self._lock:
            self._session = None
            if not blob:
                return None
            try:
                payload = vault.unseal_json(self._key, blob)
                self._session = Session.from_payload(payload)
            except (vault.SealError, InvalidSession, ValueError) as err:
                log.warning("stored session cannot be read (%s: %s); waiting for the login tool", type(err).__name__, err)
            return self._session.clone() if self._session else None

    def get(self) -> Session | None:
        with self._lock:
            return self._session.clone() if self._session else None

    def set(self, session: Session) -> None:
        with self._lock:
            self._session = session.clone()
            vault.write_private(self._path, vault.seal_json(self._key, self._session.to_dict()))

    def clear(self) -> None:
        with self._lock:
            self._session = None
            try:
                os.unlink(self._path)
            except FileNotFoundError:
                pass
