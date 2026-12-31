"""OpenAI-compatible Chat Completions facade over the Seewo notes bridge.

Pure functions only: the HTTP layer owns authentication, I/O and error
translation. Nothing here talks to Seewo, stores data or prints credentials.
The bridge is not an LLM: a "completion" is the current conversation with the
child, rendered as one assistant message, so any OpenAI-compatible AI client
can be pointed at it for quick integration tests.
"""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass

MODEL_META = "seewo-notes"            # metadata only (privacy-preserving default)
MODEL_CONTENT = "seewo-notes-content"  # includes message bodies on explicit request
MODELS = (MODEL_META, MODEL_CONTENT)
DEFAULT_MODEL = MODEL_META
MAX_ITEMS = 100
STREAM_CHUNK_CHARS = 80
MAX_OUTPUT_CHARS = 16_000

TYPE_LABELS = {"text": "文字", "image": "图片", "emoji": "表情", "card": "贺卡", "unknown": "未知"}


class ChatError(ValueError):
    """The Chat Completions request is not usable."""


@dataclass(frozen=True)
class ChatRequest:
    model: str
    stream: bool
    with_content: bool
    send: bool
    outgoing: str
    page_size: int
    refresh: bool
    max_items: int
    prompt_chars: int
    include_usage: bool


def models() -> dict:
    """``GET /v1/models`` in OpenAI's shape."""
    created = int(time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": name,
                "object": "model",
                "created": created,
                "owned_by": "seewo-bridge",
                "permission": [],
                "root": name,
                "parent": None,
            }
            for name in MODELS
        ],
    }


def error_payload(code: str, message: str, status: int) -> dict:
    """OpenAI-shaped error object, so SDKs surface a readable message."""
    if status == 401:
        kind = "authentication_error"
    elif status == 429:
        kind = "rate_limit_error"
    elif status >= 500:
        kind = "api_error"
    else:
        kind = "invalid_request_error"
    return {"error": {"message": message, "type": kind, "param": None, "code": code}}


def _content_text(value) -> str:
    """OpenAI allows a string or an array of typed content parts."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for part in value:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") in (None, "text"):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def _int_option(payload: dict, name: str, default: int, low: int, high: int) -> int:
    if name not in payload or payload[name] in (None, ""):
        return default
    try:
        value = int(payload[name])
    except (TypeError, ValueError):
        raise ChatError(f"{name} must be an integer") from None
    if not low <= value <= high:
        raise ChatError(f"{name} must be between {low} and {high}")
    return value


def _bool_option(payload: dict, name: str, default: bool = False) -> bool:
    if name not in payload:
        return default
    value = payload[name]
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def parse_request(payload) -> ChatRequest:
    """Validate an OpenAI Chat Completions body and the ``seewo_*`` extensions."""
    if not isinstance(payload, dict):
        raise ChatError("the request body must be a JSON object")
    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ChatError("model must be a non-empty string")
    model = model.strip()
    messages = payload.get("messages")
    if not isinstance(messages, list):
        raise ChatError("messages must be an array of {role, content} objects")
    outgoing = ""
    prompt_chars = 0
    for item in messages:
        if not isinstance(item, dict):
            raise ChatError("every message must be an object with role and content")
        text = _content_text(item.get("content"))
        prompt_chars += len(text)
        if item.get("role") == "user" and text.strip():
            outgoing = text.strip()  # last non-empty user message wins
    stream = _bool_option(payload, "stream")
    stream_options = payload.get("stream_options")
    include_usage = isinstance(stream_options, dict) and bool(stream_options.get("include_usage"))
    return ChatRequest(
        model=model,
        stream=stream,
        with_content=model == MODEL_CONTENT or model.endswith("-content") or _bool_option(payload, "seewo_content"),
        send=_bool_option(payload, "seewo_send"),
        outgoing=outgoing,
        page_size=_int_option(payload, "seewo_page_size", 20, 1, MAX_ITEMS),
        refresh=_bool_option(payload, "seewo_refresh"),
        max_items=_int_option(payload, "seewo_max_items", 20, 1, MAX_ITEMS),
        prompt_chars=prompt_chars,
        include_usage=include_usage,
    )


def _clean(text: str) -> str:
    return "".join(ch if ch >= " " or ch == "\t" else " " for ch in str(text)).strip()


def _fmt_time(value) -> str:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return "时间未知"
    if ms <= 0:
        return "时间未知"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000))


def format_notes(status: dict, page: dict, *, max_items: int, with_content: bool) -> str:
    """Render the current notes as one readable assistant message (no credentials)."""
    state = _clean(status.get("state") or "unknown")
    child = _clean(status.get("childName") or "未知")
    rows = page.get("Messages") or []
    rows = rows[:max_items]
    lines = [
        "希沃亲情留言桥接 · seewo-bridge",
        f"会话状态：{state}｜孩子姓名：{child}｜留言：第 {page.get('Page')} 页 / 返回 {page.get('ReturnedCount')} 条",
        f"正文：{'已显示（显式请求）' if with_content else '已隐藏（默认）'}｜缓存：{'是' if page.get('Cached') else '否'}",
        "",
    ]
    if not rows:
        lines.append("（暂无留言）")
    for row in rows:
        direction = "我 → 孩子" if row.get("IsOwn") else "孩子 → 我"
        label = TYPE_LABELS.get(row.get("TypeName"), "未知")
        prefix = f"- [{_fmt_time(row.get('SendTime'))}] {direction} | {label}"
        if with_content:
            body = _clean(row.get("Content") or "")
            if row.get("TypeName") == "card" and row.get("CardText"):
                body = body or _clean(row["CardText"])
            if not body and row.get("HasResource"):
                body = "[图片/资源消息，正文为空]"
            sender = _clean(row.get("SenderName") or "")
            if sender:
                prefix += f" | 发送者：{sender}"
            lines.append(f"{prefix} | {body or '[空]'}")
        else:
            length = row.get("ContentLength") or 0
            lines.append(f"{prefix} | [正文已隐藏，{length} 字]" + (" | [含资源]" if row.get("HasResource") else ""))
    lines += ["", "提示：孩子的最新留言在上文；如需回复，请用 seewo_send 扩展或 POST /api/send。"]
    return "\n".join(lines)[:MAX_OUTPUT_CHARS]


def _usage(request: ChatRequest, content: str) -> dict:
    prompt = request.prompt_chars // 4
    completion = len(content) // 4
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


def _seewo_extra(request: ChatRequest, status: dict, page: dict, content: str, sent) -> dict:
    return {
        "state": status.get("state"),
        "childName": status.get("childName"),
        "returnedCount": page.get("ReturnedCount"),
        "contentShown": bool(page.get("ContentShown")),
        "cached": bool(page.get("Cached")),
        "sent": bool(sent),
        "sendResult": sent,
        "characters": len(content),
    }


def completion(request: ChatRequest, status: dict, page: dict, sent=None, *,
               completion_id: str | None = None, created: int | None = None) -> dict:
    """A non-streaming ``chat.completion`` object."""
    content = format_notes(status, page, max_items=request.max_items, with_content=request.with_content)
    return {
        "id": completion_id or ("chatcmpl-" + secrets.token_hex(12)),
        "object": "chat.completion",
        "created": created if created is not None else int(time.time()),
        "model": request.model,
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": content}, "logprobs": None, "finish_reason": "stop"}
        ],
        "usage": _usage(request, content),
        "service_tier": None,
        "system_fingerprint": None,
        "seewo": _seewo_extra(request, status, page, content, sent),
    }


def stream_events(request: ChatRequest, status: dict, page: dict, sent=None, *,
                  completion_id: str | None = None, created: int | None = None) -> list[bytes]:
    """SSE ``data:`` events (chunked transfer in the HTTP layer), ending with [DONE]."""
    base = completion(request, status, page, sent, completion_id=completion_id, created=created)
    cid, stamp, model, content = base["id"], base["created"], base["model"], base["choices"][0]["message"]["content"]

    def event(payload: dict) -> bytes:
        return b"data: " + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\n"

    def chunk(delta: dict, finish=None) -> bytes:
        return event({
            "id": cid,
            "object": "chat.completion.chunk",
            "created": stamp,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}],
        })

    events = [chunk({"role": "assistant", "content": ""})]
    for offset in range(0, len(content), STREAM_CHUNK_CHARS):
        events.append(chunk({"content": content[offset:offset + STREAM_CHUNK_CHARS]}))
    events.append(chunk({}, "stop"))
    if request.include_usage:
        events.append(event({"id": cid, "object": "chat.completion.chunk", "created": stamp, "model": model,
                             "choices": [], "usage": base["usage"]}))
    events.append(b"data: [DONE]\n\n")
    return events
