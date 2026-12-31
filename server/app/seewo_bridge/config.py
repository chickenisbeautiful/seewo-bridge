"""Environment-driven configuration."""

from __future__ import annotations

import base64
import binascii
import os
from dataclasses import dataclass

TRUE_WORDS = {"1", "true", "yes", "on"}
MIN_ACCESS_KEY_LEN = 16
MIN_SESSION_KEY_BYTES = 16


class ConfigError(Exception):
    """The environment is missing a required setting or holds an invalid one."""


def _bool(env, name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in TRUE_WORDS


def _int(env, name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if not low <= value <= high:
        raise ConfigError(f"{name} must be between {low} and {high}, got {value}")
    return value


def decode_key(raw: str, name: str, min_bytes: int = MIN_SESSION_KEY_BYTES) -> bytes:
    """Decode a base64 key (standard or url-safe alphabet, padding optional)."""
    text = "".join(raw.split())
    padded = text + "=" * (-len(text) % 4)
    try:
        data = base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError):
        raise ConfigError(f"{name} is not valid base64") from None
    if len(data) < min_bytes:
        raise ConfigError(f"{name} must decode to at least {min_bytes} bytes, got {len(data)}")
    return data


def encode_key(key: bytes) -> str:
    return base64.urlsafe_b64encode(key).decode("ascii").rstrip("=")


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    data_dir: str
    access_key: str
    session_key: bytes | None
    allow_send: bool
    probe_interval: int
    send_min_interval: float
    max_image_bytes: int
    https_proxy: str | None
    log_level: str
    ai_base_url: str
    ai_api_key: str
    ai_model: str
    onebot_api_url: str
    onebot_access_token: str

    @property
    def max_json_bytes(self) -> int:
        return 64 * 1024

    @property
    def max_body_bytes(self) -> int:
        return self.max_image_bytes + 64 * 1024


def load_config(env=None) -> Config:
    env = os.environ if env is None else env
    access_key = (env.get("ACCESS_KEY") or "").strip()
    if len(access_key) < MIN_ACCESS_KEY_LEN:
        raise ConfigError(
            f"ACCESS_KEY must be set to a random string of at least {MIN_ACCESS_KEY_LEN} characters "
            "(it protects the API and is also used by the Windows login tool)"
        )
    if not all(0x21 <= ord(ch) <= 0x7E for ch in access_key):
        raise ConfigError("ACCESS_KEY must be printable ASCII without spaces")

    session_key = None
    raw_session_key = (env.get("SESSION_KEY") or "").strip()
    if raw_session_key:
        session_key = decode_key(raw_session_key, "SESSION_KEY")

    probe_interval = _int(env, "PROBE_INTERVAL", 600, 30, 24 * 3600)
    max_image_mb = _int(env, "MAX_IMAGE_MB", 20, 1, 20)

    proxy = (env.get("SEEWO_PROXY") or "").strip() or None
    if proxy and not proxy.startswith(("http://", "https://")):
        raise ConfigError("SEEWO_PROXY must start with http:// or https://")

    log_level = (env.get("LOG_LEVEL") or "INFO").strip().upper()
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        raise ConfigError("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")

    return Config(
        host=(env.get("HOST") or "0.0.0.0").strip(),
        port=_int(env, "PORT", 8080, 1, 65535),
        data_dir=(env.get("DATA_DIR") or "/data").strip(),
        access_key=access_key,
        session_key=session_key,
        allow_send=_bool(env, "ALLOW_SEND", False),
        probe_interval=probe_interval,
        send_min_interval=2.0,
        max_image_bytes=max_image_mb * 1024 * 1024,
        https_proxy=proxy,
        log_level=log_level,
        # Optional seeds for the settings file; the web panel can override them.
        ai_base_url=(env.get("AI_BASE_URL") or "").strip().rstrip("/"),
        ai_api_key=(env.get("AI_API_KEY") or "").strip(),
        ai_model=(env.get("AI_MODEL") or "").strip(),
        onebot_api_url=(env.get("ONEBOT_API_URL") or "").strip().rstrip("/"),
        onebot_access_token=(env.get("ONEBOT_ACCESS_TOKEN") or "").strip(),
    )
