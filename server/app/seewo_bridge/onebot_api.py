"""Inbound OneBot v11 HTTP API over the existing /api/* primitives.

This keeps the OneBot v11 channel intact and usable by standard clients while
the OpenAI-compatible /v1/* surface (and the dashboard) live on the same port.
OneBot's ``access_token`` is the service ACCESS_KEY.
"""

from __future__ import annotations

import hashlib

from . import __version__
from .seewo import SeewoError
from .service import InvalidInput, NoSession, NotAllowed, RateLimited, STATE_OK

ACTIONS = {
    "get_status", "get_login_info", "get_version_info", "get_friend_list",
    "can_send_image", "can_send_record", "send_msg", "send_private_msg",
}

RETCODE_OK = 0
RETCODE_FAILED = 100
RETCODE_UNSUPPORTED = 1404


def ok(data=None, message: str = "") -> dict:
    return {"status": "ok", "retcode": RETCODE_OK, "data": data if data is not None else {}, "message": message}


def failed(message: str, retcode: int = RETCODE_FAILED) -> dict:
    return {"status": "failed", "retcode": retcode, "data": None, "message": message}


def numeric_id(value: str) -> int:
    """OneBot wants numeric ids; our UIDs are opaque strings."""
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return int(digest[:14], 16)


_numeric_id = numeric_id  # kept for callers inside this module


def _plain_message(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for segment in value:
            if isinstance(segment, str):
                parts.append(segment)
            elif isinstance(segment, dict) and segment.get("type") == "text":
                data = segment.get("data") or {}
                if isinstance(data.get("text"), str):
                    parts.append(data["text"])
            else:
                raise InvalidInput("only text message segments are supported")
        return "".join(parts)
    raise InvalidInput("message must be a string or an array of text segments")


def handle(service, action: str, params) -> dict:
    if action not in ACTIONS:
        return failed(f"unsupported OneBot v11 action: {action}", RETCODE_UNSUPPORTED)
    params = params if isinstance(params, dict) else {}
    status = service.status()
    if action == "get_status":
        return ok({"online": status["state"] == STATE_OK, "good": status["state"] == STATE_OK,
                   "state": status["state"], "childName": status["childName"]})
    if action == "get_version_info":
        return ok({"app_name": "seewo-bridge", "app_version": __version__, "protocol_version": "v11"})
    if action == "get_login_info":
        parent = status.get("parentUid") or ""
        return ok({"user_id": _numeric_id(parent or "seewo-bridge"), "nickname": "seewo-bridge"})
    if action == "get_friend_list":
        child = status.get("childUid") or ""
        return ok([{"user_id": _numeric_id(child or "child"), "nickname": status.get("childName") or "孩子",
                    "remark": status.get("childName") or ""}])
    if action in ("can_send_image", "can_send_record"):
        return ok({"yes": False})

    try:
        text = _plain_message(params.get("message"))
        result = service.send("text", allow=True, text=text)
    except (InvalidInput, ValueError) as err:
        return failed(str(err))
    except NotAllowed as err:
        return failed(str(err))
    except RateLimited as err:
        return failed(str(err), 429)
    except NoSession as err:
        return failed(str(err))
    except SeewoError as err:
        return failed(f"Seewo request failed: {err.message}", 502)
    except OSError:
        return failed("the session could not be written to the data directory", 500)
    return ok({"message_id": result.get("SentAt")})
