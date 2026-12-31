"""OneBot v11 reverse-WebSocket client (stdlib only).

Lets seewo-bridge act as a OneBot v11 implementation for AstrBot's built-in
``aiocqhttp`` adapter (机器人 → OneBot). One thread keeps the WebSocket open,
a polling helper submits child notes as private-message events, and OneBot API
calls from AstrBot (``send_private_msg``/``send_msg``...) are answered with
``echo`` so replies go back to Seewo via ``service.send``.

No message body or access key is ever logged.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import queue
import select
import socket
import struct
import threading
import time
import urllib.parse

from . import onebot_api
from .onebot_api import numeric_id

log = logging.getLogger("seewo_bridge.onebot_ws")

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
POLL_INTERVAL = 5.0
MAX_SEEN = 500
MAX_FRAME = 8 * 1024 * 1024
MAX_OUTBOX = 200
ERROR_LOG_INTERVAL = 60.0


class WSError(Exception):
    """Handshake or framing problem; the message never contains credentials."""


def ws_accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key + GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def parse_ws_url(url: str) -> tuple[str, str, int, str]:
    """Return ``(scheme, host, port, path_with_query)`` for a ws:// or wss:// URL."""
    parts = urllib.parse.urlsplit((url or "").strip())
    if parts.scheme not in ("ws", "wss"):
        raise WSError("WebSocket URL must start with ws:// or wss://")
    if not parts.hostname:
        raise WSError("WebSocket URL has no host")
    try:
        port = parts.port or (443 if parts.scheme == "wss" else 80)
    except ValueError:
        raise WSError("WebSocket URL has an invalid port") from None
    path = parts.path or "/ws"
    if parts.query:
        path += "?" + parts.query
    return parts.scheme, parts.hostname, port, path


def encode_frame(payload: bytes | str, opcode: int = 1, *, mask: bool = True, fin: bool = True) -> bytes:
    """Encode one WebSocket frame (client frames must be masked)."""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    first = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    mask_bit = 0x80 if mask else 0x00
    if length < 126:
        header = bytes([first, mask_bit | length])
    elif length < 65536:
        header = bytes([first, mask_bit | 126]) + struct.pack(">H", length)
    else:
        header = bytes([first, mask_bit | 127]) + struct.pack(">Q", length)
    if not mask:
        return header + payload
    key = os.urandom(4)
    masked = bytes(byte ^ key[index % 4] for index, byte in enumerate(payload))
    return header + key + masked


class FrameParser:
    """Incremental WebSocket frame parser."""

    def __init__(self) -> None:
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[tuple[bool, int, bytes]]:
        buffer = self._buffer
        buffer.extend(data)
        frames: list[tuple[bool, int, bytes]] = []
        while len(buffer) >= 2:
            first, second = buffer[0], buffer[1]
            fin = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            pos = 2
            if length == 126:
                if len(buffer) < 4:
                    break
                length = struct.unpack(">H", bytes(buffer[2:4]))[0]
                pos = 4
            elif length == 127:
                if len(buffer) < 10:
                    break
                length = struct.unpack(">Q", bytes(buffer[2:10]))[0]
                pos = 10
            if length > MAX_FRAME:
                raise WSError("WebSocket frame is too large")
            end = pos + (4 if masked else 0) + length
            if len(buffer) < end:
                break
            payload_start = pos + (4 if masked else 0)
            payload = bytes(buffer[payload_start:end])
            if masked:
                key = bytes(buffer[pos:pos + 4])
                payload = bytes(byte ^ key[index % 4] for index, byte in enumerate(payload))
            del buffer[:end]
            frames.append((fin, opcode, payload))
        return frames


def ws_connect(url: str, *, self_id: str, token: str = "", role: str = "Universal",
               timeout: float = 10.0) -> tuple[socket.socket, bytes]:
    """Open an OneBot v11 reverse WebSocket; return ``(socket, leftover_bytes)``."""
    scheme, host, port, path = parse_ws_url(url)
    if scheme == "wss":
        import ssl

        raw = socket.create_connection((host, port), timeout=timeout)
        sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    else:
        sock = socket.create_connection((host, port), timeout=timeout)
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        default_port = 443 if scheme == "wss" else 80
        host_header = host if port == default_port else f"{host}:{port}"
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host_header}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
            f"X-Self-ID: {self_id}",
            f"X-Client-Role: {role}",
            "User-Agent: seewo-bridge",
        ]
        if token:
            lines.append("Authorization: Bearer " + token)
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(4096)
            if not chunk:
                raise WSError("connection closed during handshake")
            response += chunk
            if len(response) > 65536:
                raise WSError("handshake response is too large")
        head, leftover = response.split(b"\r\n\r\n", 1)
        head_text = head.decode("latin-1", "replace")
        lines_in = head_text.split("\r\n")
        status_parts = lines_in[0].split(" ", 2)
        if len(status_parts) < 2 or status_parts[1] != "101":
            raise WSError(f"handshake rejected: {lines_in[0][:120]}")
        headers = {}
        for line in lines_in[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        accept = headers.get("sec-websocket-accept")
        if accept and accept != ws_accept_key(key):
            raise WSError("handshake returned a bad Sec-WebSocket-Accept")
        sock.settimeout(timeout)
        return sock, leftover
    except Exception:
        sock.close()
        raise


def probe(url: str, *, self_id: str, token: str = "", timeout: float = 8.0) -> int:
    """Connect + handshake only (no events, no API calls); returns latency in ms."""
    started = time.monotonic()
    sock, _leftover = ws_connect(url, self_id=self_id, token=token, timeout=timeout)
    try:
        try:
            sock.sendall(encode_frame(b"", 8))
        except OSError:
            pass
    finally:
        sock.close()
    return int((time.monotonic() - started) * 1000)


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
        return "".join(parts)
    return ""


def _message_id(value) -> int:
    text = str(value or "").strip()
    if not text:
        return int(time.time() * 1000) & 0x7FFFFFFF
    try:
        number = int(text, 16) if not text.isdigit() else int(text, 10)
    except ValueError:
        number = int(hashlib.sha1(text.encode("utf-8")).hexdigest()[:8], 16)
    return (number & 0x7FFFFFFF) or 1


class ReverseWsClient(threading.Thread):
    """Background OneBot v11 reverse-WebSocket client driven by the OneBot settings."""

    def __init__(self, service, settings, *, poll_interval: float = POLL_INTERVAL) -> None:
        super().__init__(name="onebot-ws", daemon=True)
        self.service = service
        self.settings = settings
        self.poll_interval = poll_interval
        self._stop_event = threading.Event()
        self._connected = threading.Event()
        self._seen: set[str] = set()
        self._seen_order: list[str] = []
        self._baseline_done = False
        self._outbox: "queue.Queue[dict]" = queue.Queue(maxsize=MAX_OUTBOX)
        self._last_error = ""
        self._last_error_at = 0.0
        self._error_logged_at = 0.0

    # -- observable state (for logs / diagnostics) ---------------------------------
    def is_connected(self) -> bool:
        return self._connected.is_set()

    def state(self) -> dict:
        cfg = self._config()
        return {
            "connected": self._connected.is_set(),
            "url": cfg["url"] if cfg else "",
            "selfId": cfg["self_id"] if cfg else "",
            "lastError": self._last_error,
            "lastErrorAt": self._last_error_at or None,
        }

    def stop(self) -> None:
        self._stop_event.set()
        self._connected.clear()

    def _record_error(self, message: str) -> None:
        self._last_error = message[:200]
        self._last_error_at = int(time.time() * 1000)
        now = time.monotonic()
        if now - self._error_logged_at >= ERROR_LOG_INTERVAL:
            self._error_logged_at = now
            log.warning("onebot ws: %s", self._last_error)

    # -- configuration -------------------------------------------------------------
    def _config(self) -> dict | None:
        try:
            onebot = self.settings.get()["onebot"]
        except Exception:
            return None
        if not onebot.get("enabled") or onebot.get("mode") != "ws_client":
            return None
        url = str(onebot.get("apiUrl") or "").strip()
        if not url:
            return None
        self_id = str(onebot.get("selfId") or "").strip()
        if not self_id:
            self_id = str(numeric_id("seewo-bridge"))
        elif not self_id.isdigit():
            self_id = str(numeric_id(self_id))
        token = str(onebot.get("accessToken") or "")
        event_user = str(onebot.get("eventUserId") or "").strip()
        if event_user.isdigit():
            event_uid = int(event_user)
        elif event_user:
            event_uid = numeric_id(event_user)
        else:
            event_uid = numeric_id("seewo-child")
        return {
            "url": url,
            "self_id": self_id,
            "token": token,
            "event_uid": event_uid,
            "sig": (url, self_id, token, event_uid),
        }

    def _current_sig(self):
        cfg = self._config()
        return cfg["sig"] if cfg else None

    # -- thread entry --------------------------------------------------------------
    def run(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            cfg = self._config()
            if cfg is None:
                self._connected.clear()
                backoff = 1.0
                self._stop_event.wait(0.5)
                continue
            try:
                self._session(cfg)
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001 - keep the connector alive
                self._connected.clear()
                message = str(exc) if isinstance(exc, WSError) else type(exc).__name__
                self._record_error(message or type(exc).__name__)
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2, 15.0)

    # -- one connection ------------------------------------------------------------
    def _session(self, cfg: dict) -> None:
        sock, leftover = ws_connect(cfg["url"], self_id=cfg["self_id"], token=cfg["token"])
        parser = FrameParser()
        poller_stop = threading.Event()
        poller = threading.Thread(target=self._poll_loop, args=(poller_stop, cfg),
                                  name="onebot-ws-poll", daemon=True)
        self._connected.set()
        log.info("onebot ws connected to %s (self_id=%s)", cfg["url"], cfg["self_id"])
        # Standard OneBot v11 lifecycle announcement (AstrBot logs "适配器已连接" on it).
        lifecycle = {"time": int(time.time()), "self_id": int(cfg["self_id"]), "post_type": "meta_event",
                     "meta_event_type": "lifecycle", "sub_type": "connect"}
        sock.sendall(encode_frame(json.dumps(lifecycle).encode("utf-8")))
        fragment_opcode: int | None = None
        fragment = bytearray()
        try:
            poller.start()
            if leftover:
                self._consume(sock, parser.feed(leftover), cfg, fragment)
            while not self._stop_event.is_set():
                if self._current_sig() != cfg["sig"]:
                    break
                self._flush_outbox(sock)
                readable, _, _ = select.select([sock], [], [], 0.2)
                if not readable:
                    continue
                data = sock.recv(65536)
                if not data:
                    break
                for fin, opcode, payload in parser.feed(data):
                    if opcode == 8:  # close
                        return
                    if opcode == 9:  # ping
                        sock.sendall(encode_frame(payload, 10))
                        continue
                    if opcode == 10:  # pong
                        continue
                    if opcode in (1, 2):
                        if fin:
                            self._handle_frame(sock, payload)
                        else:
                            fragment_opcode = opcode
                            fragment = bytearray(payload)
                        continue
                    if opcode == 0 and fragment_opcode is not None:
                        fragment.extend(payload)
                        if fin:
                            self._handle_frame(sock, bytes(fragment))
                            fragment_opcode = None
                            fragment = bytearray()
        finally:
            poller_stop.set()
            if poller.is_alive():
                poller.join(timeout=2.0)
            try:
                sock.close()
            except OSError:
                pass
            self._connected.clear()
            if not self._stop_event.is_set():
                log.info("onebot ws disconnected from %s", cfg["url"])

    def _consume(self, sock, frames, cfg, fragment_state) -> None:
        for _fin, opcode, payload in frames:
            if opcode == 9:
                sock.sendall(encode_frame(payload, 10))
            elif opcode in (1, 2):
                self._handle_frame(sock, payload)

    def _flush_outbox(self, sock) -> None:
        while True:
            try:
                event = self._outbox.get_nowait()
            except queue.Empty:
                return
            try:
                sock.sendall(encode_frame(json.dumps(event, ensure_ascii=False).encode("utf-8")))
            except OSError:
                # Keep the event for the next connection (best effort).
                try:
                    self._outbox.put_nowait(event)
                except queue.Full:
                    pass
                raise

    def _handle_frame(self, sock, payload: bytes) -> None:
        try:
            request = json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(request, dict):
            return
        action = request.get("action")
        if not isinstance(action, str) or not action:
            return  # API result / unknown frame: nothing to answer
        params = request.get("params") if isinstance(request.get("params"), dict) else {}
        result = onebot_api.handle(self.service, action, params)
        if request.get("echo") is not None:
            result["echo"] = request["echo"]
        sock.sendall(encode_frame(json.dumps(result, ensure_ascii=False).encode("utf-8")))

    # -- note polling --------------------------------------------------------------
    def _remember(self, message_id: str) -> None:
        self._seen.add(message_id)
        self._seen_order.append(message_id)
        if len(self._seen_order) > MAX_SEEN:
            self._seen.discard(self._seen_order.pop(0))

    def _build_event(self, row: dict, text: str, status: dict, cfg: dict) -> dict:
        now = int(time.time())
        try:
            sent_at = int(row.get("SendTime") or 0) // 1000 or now
        except (TypeError, ValueError):
            sent_at = now
        uid = cfg["event_uid"]
        return {
            "time": sent_at,
            "self_id": int(cfg["self_id"]),
            "post_type": "message",
            "message_type": "private",
            "sub_type": "friend",
            "message_id": _message_id(row.get("Id")),
            "user_id": uid,
            "message": [{"type": "text", "data": {"text": text}}],
            "raw_message": text,
            "font": 0,
            "sender": {"user_id": uid, "nickname": str(status.get("childName") or "孩子"),
                       "sex": "unknown", "age": 0},
            "message_format": "array",
        }

    def _poll_loop(self, poller_stop: threading.Event, cfg: dict) -> None:
        while not poller_stop.is_set() and not self._stop_event.is_set():
            try:
                if self._current_sig() != cfg["sig"]:
                    return
                status = self.service.status()
                page = self.service.read_notes(page=1, page_size=20, with_content=True, refresh=True)
                rows = page.get("Messages") or []
                fresh = []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    message_id = str(row.get("Id") or "").strip()
                    if not message_id or message_id in self._seen:
                        continue
                    self._remember(message_id)
                    fresh.append(row)
                if not self._baseline_done:
                    self._baseline_done = True
                    log.info("onebot ws baseline: %d existing note(s) marked as read", len(fresh))
                else:
                    for row in fresh:
                        if row.get("IsOwn"):
                            continue
                        type_name = str(row.get("TypeName") or "")
                        content = str(row.get("Content") or "").strip()
                        if type_name == "emoji":
                            text = "[孩子发来一个希沃内置表情]"
                        elif content:
                            text = content
                        else:
                            continue
                        event = self._build_event(row, text, status, cfg)
                        try:
                            self._outbox.put_nowait(event)
                        except queue.Full:
                            log.warning("onebot ws outbox is full; dropping a note event")
            except Exception as exc:  # noqa: BLE001 - poll failures are recorded and retried
                self._record_error(f"poll failed: {type(exc).__name__}")
            poller_stop.wait(self.poll_interval)
