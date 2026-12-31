"""Shared helpers for the seewo-bridge test-suite."""

from __future__ import annotations

import base64
import copy
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "app"))

from seewo_bridge.seewo import (  # noqa: E402
    ACTION_NOTES,
    ACTION_SEND_NOTE,
    ACTION_UPLOAD_POLICY,
    SeewoError,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + bytes(64)
JPEG_BYTES = b"\xff\xd8\xff\xe0" + bytes(64)

PARENT = "a0b1c2d3e4f5061728394a5b6c7d8e9f"
CHILD = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
SCHOOL = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
CLASS = "9f8e7d6c5b4a39281706f5e4d3c2b1a0"


def sc_data(payload: dict) -> str:
    return "scData:" + base64.b64encode(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii")


def sample_item(**overrides) -> dict:
    item = {
        "id": "msg-1",
        "type": 1,
        "content": "hello",
        "senderUid": PARENT,
        "receiverUid": CHILD,
        "schoolUid": SCHOOL,
        "classUid": CLASS,
        "sendTime": 1_797_752_234_000,
        "resUrl": None,
        "resConfig": None,
        "senderName": "",
        "receiverName": "",
    }
    item.update(overrides)
    return item


def notes_data(items, *, page=1, page_size=20, total=None) -> dict:
    return {"result": items, "page": page, "pageSize": page_size, "totalCount": total if total is not None else len(items)}


def notes_payload(items, **kwargs) -> dict:
    """Decoded notes reply, exactly what SeewoClient.call() hands to the service."""
    return {"statusCode": 200, "message": "ok", "data": notes_data(items, **kwargs)}


def wire_notes_payload(items, **kwargs) -> dict:
    """Wire format with scData:<base64>, for tests that talk to a stub server."""
    return {"statusCode": 200, "message": "ok", "data": sc_data(notes_data(items, **kwargs))}


def session_payload(**overrides) -> dict:
    """A valid session as the Windows login tool would push it."""
    payload = {
        "schema": 1,
        "token": "5f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0",
        "parentUid": PARENT,
        "childUid": CHILD,
        "defaultSchoolUid": SCHOOL,
        "cookies": [{"name": "connect.magick", "value": "abc123", "expiresAtMs": None}],
        "expiresAtMs": 1_797_752_234_000,
        "syncedAtMs": 1_797_752_200_000,
        "source": "test/1.0",
    }
    payload.update(overrides)
    return payload


class FakeSeewo:
    """Duck-typed stand-in for ``SeewoClient``; records calls and can be told to fail."""

    def __init__(self):
        self.calls: list[tuple[str, dict, str]] = []
        self.uploads: list[tuple[bytes, str, str, str]] = []
        self.renew_count = 0
        self.items = [sample_item()]
        self.notes_error: SeewoError | None = None
        self.send_error: SeewoError | None = None
        self.protocol_errors_left = 0
        self.upload_error: SeewoError | None = None

    @property
    def notes_calls(self):
        return [call for call in self.calls if call[0] == ACTION_NOTES]

    @property
    def send_calls(self):
        return [call for call in self.calls if call[0] == ACTION_SEND_NOTE]

    def call(self, action, params, cookie_header):
        self.calls.append((action, copy.deepcopy(params), cookie_header))
        if self.protocol_errors_left > 0:
            self.protocol_errors_left -= 1
            raise SeewoError("protocol", "non-JSON reply (HTTP 200)")
        if action == ACTION_NOTES:
            if self.notes_error:
                raise self.notes_error
            page = int(params.get("start") or 1)
            size = int(params.get("pageSize") or 20)
            offset = (page - 1) * size
            return notes_payload(self.items[offset:offset + size], page=page, page_size=size)
        if action == ACTION_SEND_NOTE:
            if self.send_error:
                raise self.send_error
            return {"statusCode": 200, "message": "ok", "data": None}
        if action == ACTION_UPLOAD_POLICY:
            return {"statusCode": 200, "data": {"policyResult": {"uploadUrl": "https://files.example/u", "formFields": [{"name": "k", "value": "v"}]}}}
        return {"statusCode": 200}

    def renew_cookie(self, token):
        self.renew_count += 1
        return [("acw_tc", "fresh"), ("connect.magick", "magick")]

    def upload_image(self, file_bytes, filename, mime, client_uid, cookie_header):
        self.uploads.append((file_bytes, filename, mime, client_uid))
        if self.upload_error:
            raise self.upload_error
        return {"downloadUrl": "https://files.example/private/x.png", "fileKey": "file-key-1", "appId": 32475}


def temp_dir():
    return tempfile.TemporaryDirectory(prefix="seewo-bridge-test-")
