"""Pure helpers for the note list returned by GET_KIDNOTE_V1_BYPARENTUID_BYCHILDUID_NOTES."""

from __future__ import annotations

import json

TYPE_NAMES = {1: "text", 4: "image", 5: "emoji", 6: "card"}
MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 20


def notes_items(payload: dict) -> list[dict]:
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    items = data.get("result")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _text(value) -> str:
    return "" if value is None else str(value)


def _has(value) -> bool:
    return bool(_text(value).strip())


def card_text(res_config) -> str | None:
    """The greeting-card body stored inside ``resConfig.content``."""
    try:
        config = json.loads(res_config) if isinstance(res_config, str) else res_config
        content = config.get("content") if isinstance(config, dict) else None
        if isinstance(content, str):
            content = json.loads(content)
        for item in content or []:
            if isinstance(item, dict) and item.get("type") == 2:
                return _text(item.get("text"))
    except (ValueError, TypeError, AttributeError):
        return None
    return None


def summarize_message(item: dict, parent_uid: str, with_content: bool) -> dict:
    """Metadata-only row by default; the body and resource links only on explicit request."""
    content = _text(item.get("content"))
    row = {
        "Id": _text(item.get("id")),
        "Type": item.get("type"),
        "TypeName": TYPE_NAMES.get(item.get("type"), "unknown"),
        "SendTime": item.get("sendTime"),
        "IsOwn": _text(item.get("senderUid")) == parent_uid,
        "ContentLength": len(content),
        "HasResource": _has(item.get("resUrl")),
        "HasCardConfig": _has(item.get("resConfig")),
    }
    if with_content:
        row["Content"] = content
        row["SenderName"] = _text(item.get("senderName"))
        if row["HasResource"]:
            row["ResourceUrl"] = _text(item.get("resUrl"))
            row["ResourceFileKey"] = _text(item.get("resFileKey"))
        if item.get("type") == 6 and row["HasCardConfig"]:
            row["CardText"] = card_text(item.get("resConfig"))
    return row


def summarize_page(payload: dict, parent_uid: str, *, page: int, page_size: int, with_content: bool, cached: bool, fetched_at: int) -> dict:
    items = notes_items(payload)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    rows = [summarize_message(item, parent_uid, with_content) for item in items]
    return {
        "Success": True,
        "Mode": "read-only",
        "Action": "GET_KIDNOTE_V1_BYPARENTUID_BYCHILDUID_NOTES",
        "ApiStatusCode": payload.get("statusCode"),
        "ApiCode": payload.get("code"),
        "TotalCount": data.get("totalCount"),
        "ReturnedCount": len(rows),
        "Page": page,
        "PageSize": page_size,
        "MessageProperties": list(items[0].keys()) if items else [],
        "Messages": rows,
        "ContentShown": with_content,
        "Cached": cached,
        "FetchedAt": fetched_at,
    }


def infer_context(payload: dict) -> tuple[str, str]:
    """``(schoolUid, classUid)`` from the first message that carries both."""
    for item in notes_items(payload):
        school, klass = _text(item.get("schoolUid")).strip(), _text(item.get("classUid")).strip()
        if school and klass:
            return school, klass
    return "", ""


def infer_child_name(payload: dict, parent_uid: str) -> str:
    """Best-effort child name from the notes themselves (no extra API needed).

    Messages sent by the child carry ``senderName``; our own messages sometimes
    carry the child's name in ``receiverName``. Either way the value never comes
    from the caller, so the service needs no extra credentials or storage field.
    """
    items = notes_items(payload)
    own, others = [], []
    for item in items:
        (own if _text(item.get("senderUid")) == parent_uid else others).append(item)
    for item in others:
        name = _text(item.get("senderName")).strip()
        if name:
            return name
    for item in own:
        name = _text(item.get("receiverName")).strip()
        if name:
            return name
    return ""


def clamp_pagination(page_size, page) -> tuple[int, int]:
    """The upstream API pages by number (``start`` in its request = 1-based page)."""
    try:
        size = DEFAULT_PAGE_SIZE if page_size in (None, "") else int(page_size)
        number = 1 if page in (None, "") else int(page)
    except (TypeError, ValueError):
        raise ValueError("pageSize and page must be integers") from None
    if not 1 <= size <= MAX_PAGE_SIZE:
        raise ValueError(f"pageSize must be between 1 and {MAX_PAGE_SIZE}")
    if not 1 <= number <= 1_000_000:
        raise ValueError("page must be a positive page number")
    return size, number


def card_config(download_url: str, text: str) -> str:
    """``resConfig`` for a custom greeting card (one text block on the uploaded image)."""
    content = [
        {
            "type": 2,
            "text": text,
            "xp": 8,
            "yp": 38,
            "w": 84,
            "h": 100,
            "lineHeight": 40,
            "fontSize": 28,
            "fontColor": "#19191a",
        }
    ]
    return json.dumps(
        {
            "bgUrl": download_url,
            "width": 960,
            "height": 540,
            "templateId": "",
            "content": json.dumps(content, ensure_ascii=False, separators=(",", ":")),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
