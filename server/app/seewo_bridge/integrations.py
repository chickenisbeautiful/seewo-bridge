"""Tiny stdlib clients for an OpenAI-compatible LLM and a OneBot v11 HTTP API.

Both are *outbound* integrations configured from the web panel. No credential
is ever logged: errors carry only the kind, status and a short server message.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

from . import onebot_ws
from .onebot_api import numeric_id

TIMEOUT = 20.0
MAX_REPLY_CHARS = 200


class IntegrationError(Exception):
    def __init__(self, message: str, kind: str = "network", status: int | None = None):
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.status = status


def _post_json(url: str, payload: dict, headers: dict, timeout: float = TIMEOUT) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json", **headers,
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(1 << 20)
            status = response.status
    except urllib.error.HTTPError as err:
        raise IntegrationError(f"HTTP {err.code} from the integration endpoint", "http", err.code) from None
    except (urllib.error.URLError, OSError, TimeoutError) as err:
        raise IntegrationError(f"cannot reach the integration endpoint ({type(err).__name__})") from None
    try:
        result = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise IntegrationError("the integration endpoint did not return JSON", "protocol", status) from None
    if not isinstance(result, dict):
        raise IntegrationError("the integration endpoint returned an unexpected shape", "protocol", status)
    return result


def _post_event(url: str, payload: dict, headers: dict, timeout: float = TIMEOUT) -> tuple[int, dict]:
    """Post a OneBot v11 event; aiocqhttp answers 204 with an empty body."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", **headers,
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(1 << 20)
            status = response.status
    except urllib.error.HTTPError as err:
        raise IntegrationError(f"HTTP {err.code} from the integration endpoint", "http", err.code) from None
    except (urllib.error.URLError, OSError, TimeoutError) as err:
        raise IntegrationError(f"cannot reach the integration endpoint ({type(err).__name__})") from None
    try:
        result = json.loads(raw.decode("utf-8")) if raw.strip() else {}
    except (ValueError, UnicodeDecodeError):
        raise IntegrationError("the integration endpoint did not return JSON", "protocol", status) from None
    if not isinstance(result, dict):
        raise IntegrationError("the integration endpoint returned an unexpected shape", "protocol", status)
    return status, result


def _ai_config(settings: dict) -> dict:
    ai = settings["ai"]
    if not ai.get("enabled"):
        raise IntegrationError("AI integration is switched off", "config")
    if not ai.get("baseUrl") or not ai.get("model"):
        raise IntegrationError("AI base URL and model are required", "config")
    return ai


def ai_complete(settings: dict, messages: list, *, max_tokens: int = 200) -> str:
    """One non-streaming chat completion; returns the assistant text."""
    ai = _ai_config(settings)
    url = ai["baseUrl"].rstrip("/") + "/chat/completions"
    headers = {"Authorization": "Bearer " + ai["apiKey"]} if ai.get("apiKey") else {}
    result = _post_json(url, {"model": ai["model"], "messages": messages, "max_tokens": max_tokens, "stream": False}, headers)
    if result.get("error"):
        message = result["error"].get("message") if isinstance(result["error"], dict) else str(result["error"])
        raise IntegrationError(f"AI error: {message}"[:300], "api")
    try:
        text = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise IntegrationError("AI response has no assistant message", "protocol") from None
    return str(text or "").strip()


def ai_test(settings: dict) -> dict:
    started = time.monotonic()
    text = ai_complete(settings, [{"role": "user", "content": "只回复两个字：收到"}], max_tokens=16)
    return {"ok": True, "model": settings["ai"]["model"], "sample": text[:60], "latencyMs": int((time.monotonic() - started) * 1000)}


def build_reply_prompt(status: dict, page: dict, system_prompt: str) -> list:
    """Recent notes as chat messages for the AI (explicitly requested bodies only)."""
    rows = page.get("Messages") or []
    lines = []
    for row in rows[:20]:
        direction = "家长" if row.get("IsOwn") else (status.get("childName") or "孩子")
        body = row.get("Content") or ("[图片/资源]" if row.get("HasResource") else "")
        lines.append(f"{direction}：{body}")
    # Notes pages are chronological (oldest -> newest), so keep this order for the AI.
    context = "\n".join(lines) if lines else "（暂无留言）"
    return [
        {"role": "system", "content": system_prompt or AI_FALLBACK_PROMPT},
        {"role": "user", "content": "最近的亲情留言（按时间从旧到新）：\n" + context + "\n\n请写一句要发给孩子的回复。"},
    ]


AI_FALLBACK_PROMPT = "你是家长的留言助手，写一句简短温暖的中文回复，不要解释。"


def _onebot_config(settings: dict) -> dict:
    onebot = settings["onebot"]
    if not onebot.get("enabled"):
        raise IntegrationError("OneBot integration is switched off", "config")
    if not onebot.get("apiUrl"):
        raise IntegrationError("OneBot API URL is required", "config")
    return onebot


def _astrbot_self_id(onebot: dict) -> int | str:
    value = str(onebot.get("selfId") or "").strip()
    if not value:
        return numeric_id("seewo-bridge")
    return int(value) if value.isdigit() else value


def astrbot_event_url(onebot: dict) -> str:
    return onebot["apiUrl"].rstrip("/") + "/"


def astrbot_event_headers(onebot: dict) -> dict:
    return {"X-Self-ID": str(_astrbot_self_id(onebot))}


def onebot_call(settings: dict, action: str, params: dict | None = None) -> dict:
    onebot = _onebot_config(settings)
    url = onebot["apiUrl"].rstrip("/") + "/" + action
    headers = {"Authorization": "Bearer " + onebot["accessToken"]} if onebot.get("accessToken") else {}
    result = _post_json(url, params or {}, headers)
    retcode = result.get("retcode")
    if retcode not in (None, 0):
        raise IntegrationError(f"OneBot retcode {retcode}: {result.get('message') or result.get('wording') or 'failed'}", "api")
    return result


def _self_id_for_ws(onebot: dict) -> str:
    value = str(onebot.get("selfId") or "").strip()
    if not value:
        return str(numeric_id("seewo-bridge"))
    return value if value.isdigit() else str(numeric_id(value))


def onebot_test(settings: dict) -> dict:
    started = time.monotonic()
    onebot = _onebot_config(settings)
    if onebot.get("mode") == "ws_client":
        # Handshake only: no event is submitted and no note is sent.
        url = str(onebot.get("apiUrl") or "").strip()
        if not url.startswith(("ws://", "wss://")):
            raise IntegrationError("onebot.apiUrl must start with ws:// or wss:// in ws_client mode", "config")
        try:
            # A different X-Self-ID than the live connector, so probing never
            # overwrites/removes the persistent client's API slot in AstrBot.
            probe_id = str(numeric_id("seewo-bridge-probe"))
            latency = onebot_ws.probe(url, self_id=probe_id, token=onebot.get("accessToken") or "")
        except onebot_ws.WSError as err:
            raise IntegrationError(f"OneBot WebSocket handshake failed: {err}"[:240], "api") from None
        except OSError as err:
            raise IntegrationError(f"cannot reach the OneBot WebSocket endpoint ({type(err).__name__})") from None
        return {"ok": True, "status": 101, "nickname": "astrbot (OneBot 反向 WebSocket)",
                "latencyMs": int((time.monotonic() - started) * 1000)}
    if onebot.get("mode") == "astrbot":
        # A lifecycle meta event only logs "adapter connected" in AstrBot: it does
        # not enter the LLM pipeline or send anything to the connected QQ bot.
        event = {
            "post_type": "meta_event", "meta_event_type": "lifecycle", "sub_type": "connect",
            "self_id": _astrbot_self_id(onebot), "time": int(time.time()),
        }
        status, _ = _post_event(astrbot_event_url(onebot), event, astrbot_event_headers(onebot))
        return {"ok": True, "status": status, "nickname": "astrbot (aiocqhttp)",
                "latencyMs": int((time.monotonic() - started) * 1000)}
    try:
        result = onebot_call(settings, "get_status", {})
    except IntegrationError as err:
        if err.kind != "api":
            raise
        result = onebot_call(settings, "get_login_info", {})
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    return {
        "ok": True,
        "status": result.get("status"),
        "online": data.get("online"),
        "nickname": data.get("nickname"),
        "latencyMs": int((time.monotonic() - started) * 1000),
    }


def onebot_report(settings: dict, text: str, *, child_name: str = "") -> dict:
    """Push one message to the configured OneBot (explicit button only)."""
    onebot = _onebot_config(settings)
    if onebot.get("mode") == "ws_client":
        raise IntegrationError("ws_client mode pushes new child notes automatically; manual report is not needed", "config")
    if onebot.get("mode") == "astrbot":
        # OneBot v11 private message event, as aiocqhttp's HTTP POST endpoint expects.
        user = str(onebot.get("eventUserId") or "").strip()
        user_id = int(user) if user.isdigit() else (numeric_id("seewo-child") if not user else user)
        message_id = int(time.time() * 1000)
        event = {
            "post_type": "message", "message_type": "private", "sub_type": "friend",
            "message_id": message_id, "user_id": user_id,
            "message": [{"type": "text", "data": {"text": text}}],
            "raw_message": text, "font": 0,
            "sender": {"user_id": user_id, "nickname": child_name or "孩子"},
            "self_id": _astrbot_self_id(onebot), "time": int(time.time()),
        }
        status, _ = _post_event(astrbot_event_url(onebot), event, astrbot_event_headers(onebot))
        return {"ok": True, "retcode": 0, "messageId": message_id, "status": status}
    user_id = str(onebot.get("reportUserId") or "").strip()
    if not user_id:
        raise IntegrationError("OneBot report user id is required", "config")
    params = {"message_type": "private", "user_id": int(user_id) if user_id.isdigit() else user_id, "message": text}
    result = onebot_call(settings, "send_msg", params)
    return {"ok": True, "retcode": result.get("retcode", 0), "messageId": (result.get("data") or {}).get("message_id") if isinstance(result.get("data"), dict) else None}
