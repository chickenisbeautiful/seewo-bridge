"""Encrypted, on-disk settings for the AI and OneBot v11 integrations.

Secrets (the AI api key and the OneBot access token) are sealed with the same
master key as the session, so ``data/`` never contains them in clear text. The
HTTP layer only ever sees ``view()``, which masks those values.
"""

from __future__ import annotations

import copy
import logging
import threading

from . import vault

log = logging.getLogger("seewo_bridge.settings")

FILE = "settings.seal"
MAX_URL = 512
MAX_TEXT = 2000

AI_DEFAULTS = {
    "enabled": False,
    "baseUrl": "",
    "apiKey": "",
    "model": "",
    "systemPrompt": "你是家长的留言助手。请根据最近的亲情留言，写一句简短、温暖、适合发给孩子的中文回复，不要解释，不要加引号。",
}
ONEBOT_MODES = ("http_api", "astrbot", "ws_client")
ONEBOT_DEFAULTS = {
    "enabled": False,
    "apiUrl": "",
    "accessToken": "",
    "reportEnabled": False,
    "reportUserId": "",
    "mode": "http_api",
    "selfId": "",
    "eventUserId": "",
}


class SettingsError(ValueError):
    """The settings payload is malformed or the file cannot be used."""


def _defaults() -> dict:
    return {"ai": dict(AI_DEFAULTS), "onebot": dict(ONEBOT_DEFAULTS)}


def _url(value, name: str, schemes: tuple[str, ...] = ("http://", "https://")) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise SettingsError(f"{name} must be a string")
    result = value.strip().rstrip("/")
    if len(result) > MAX_URL:
        raise SettingsError(f"{name} is too long")
    if result and not result.startswith(schemes):
        raise SettingsError(f"{name} must start with " + " or ".join(schemes))
    return result


def _text(value, name: str, limit: int = MAX_TEXT) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise SettingsError(f"{name} must be a string")
    if len(value) > limit:
        raise SettingsError(f"{name} cannot exceed {limit} characters")
    return value


def _bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


class SettingsStore:
    """Thread-safe settings with an encrypted file and masked read-outs."""

    def __init__(self, data_dir: str, key: bytes, initial: dict | None = None):
        self.path = data_dir + "/" + FILE if not data_dir.endswith(("/", "\\")) else data_dir + FILE
        self.key = key
        self._lock = threading.RLock()
        self._data = _defaults()
        self.last_test: dict = {"ai": None, "onebot": None}
        self.last_report: dict | None = None
        blob = vault.read_bytes(self.path)
        if blob is not None:
            try:
                loaded = vault.unseal_json(self.key, blob)
                self._merge(self._data, loaded if isinstance(loaded, dict) else {})
            except (vault.SealError, ValueError, OSError) as err:
                raise SettingsError(f"cannot read {FILE}: {err}") from err
        elif initial:
            self._merge(self._data, initial)

    @staticmethod
    def _merge(target: dict, patch: dict) -> None:
        for section in ("ai", "onebot"):
            values = patch.get(section)
            if not isinstance(values, dict):
                continue
            for name, value in values.items():
                if name in target[section]:
                    target[section][name] = value

    def _persist(self) -> None:
        try:
            vault.write_private(self.path, vault.seal_json(self.key, self._data))
        except OSError as err:
            raise SettingsError(f"cannot write settings: {err}") from err

    def get(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._data)

    def view(self) -> dict:
        """Never expose secrets; say whether one is configured instead."""
        with self._lock:
            ai, onebot = self._data["ai"], self._data["onebot"]
            return {
                "ai": {name: ai[name] for name in ("enabled", "baseUrl", "model", "systemPrompt")} | {"hasApiKey": bool(ai["apiKey"])},
                "onebot": {name: onebot[name] for name in ("enabled", "apiUrl", "reportEnabled", "reportUserId", "mode", "selfId", "eventUserId")} | {"hasAccessToken": bool(onebot["accessToken"])},
                "lastTest": copy.deepcopy(self.last_test),
                "lastReport": copy.deepcopy(self.last_report),
                "aiReady": bool(ai["enabled"] and ai["baseUrl"] and ai["model"]),
                "onebotReady": bool(onebot["enabled"] and onebot["apiUrl"]),
            }

    def update(self, patch) -> dict:
        """Partial update. Omitting a secret keeps it; null/"" clears it."""
        if not isinstance(patch, dict):
            raise SettingsError("the body must be a JSON object")
        with self._lock:
            data = copy.deepcopy(self._data)
            for section, defaults in (("ai", AI_DEFAULTS), ("onebot", ONEBOT_DEFAULTS)):
                values = patch.get(section)
                if values is None:
                    continue
                if not isinstance(values, dict):
                    raise SettingsError(f"{section} must be an object")
                for name, value in values.items():
                    if name not in defaults:
                        continue
                    if name == "baseUrl":
                        data[section][name] = _url(value, name)
                    elif name == "apiUrl":
                        data[section][name] = _url(value, name, ("http://", "https://", "ws://", "wss://"))
                    elif name in ("apiKey", "accessToken"):
                        if value in (None, ""):
                            data[section][name] = ""
                        else:
                            data[section][name] = _text(value, name, 512)
                    elif name in ("enabled", "reportEnabled"):
                        data[section][name] = _bool(value)
                    elif name == "mode":
                        if value not in ONEBOT_MODES:
                            raise SettingsError("onebot.mode must be http_api or astrbot")
                        data[section][name] = value
                    elif name in ("selfId", "eventUserId"):
                        data[section][name] = _text(value, name, 64).strip()
                    else:
                        data[section][name] = _text(value, name)
            onebot = data["onebot"]
            if onebot["enabled"] and onebot["mode"] == "ws_client" and onebot["apiUrl"] \
                    and not onebot["apiUrl"].startswith(("ws://", "wss://")):
                raise SettingsError("onebot.apiUrl must start with ws:// or wss:// when mode is ws_client")
            self._data = data
            self._persist()
            log.info("integration settings updated")
            return self.view()

    def note_test(self, which: str, result: dict) -> None:
        with self._lock:
            self.last_test[which] = result

    def note_report(self, result: dict) -> None:
        with self._lock:
            self.last_report = result
