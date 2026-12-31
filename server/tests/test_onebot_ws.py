"""Tests for the OneBot v11 reverse-WebSocket client (stdlib fake server)."""

import base64
import hashlib
import json
import socket
import threading
import time
import unittest

import support
from seewo_bridge import integrations, onebot_ws
from seewo_bridge.onebot_ws import FrameParser, ReverseWsClient, encode_frame, parse_ws_url, probe, ws_accept_key

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def wait_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


class FakeAstrBotServer:
    """Minimal aiocqhttp-like reverse-WebSocket server for tests."""

    def __init__(self, required_token=None):
        self.required_token = required_token
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(5)
        self.port = self.listener.getsockname()[1]
        self.connections = []
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.port}/ws"

    def close(self):
        self._stop.set()
        try:
            self.listener.close()
        except OSError:
            pass
        for info in list(self.connections):
            try:
                info["conn"].close()
            except OSError:
                pass
        self.thread.join(timeout=3)

    def _accept_loop(self):
        self.listener.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            info = {"conn": conn, "headers": {}, "path": "", "received": [], "lock": threading.Lock(),
                    "parser": FrameParser(), "status": None}
            with self.lock:
                self.connections.append(info)
            threading.Thread(target=self._serve, args=(info,), daemon=True).start()

    def _serve(self, info):
        conn = info["conn"]
        conn.settimeout(5)
        raw = b""
        try:
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                raw += chunk
            head, rest = raw.split(b"\r\n\r\n", 1)
            lines = head.decode("latin-1").split("\r\n")
            info["path"] = lines[0].split(" ")[1]
            for line in lines[1:]:
                if ":" in line:
                    name, value = line.split(":", 1)
                    info["headers"][name.strip().lower()] = value.strip()
            token = info["headers"].get("authorization", "")
            if self.required_token and token not in ("Bearer " + self.required_token, "token " + self.required_token):
                info["status"] = 401
                conn.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
                return
            key = info["headers"]["sec-websocket-key"]
            accept = base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest()).decode()
            info["status"] = 101
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        finally:
            pass
        conn.settimeout(0.1)
        closed = False

        def consume(data):
            nonlocal closed
            for _fin, opcode, payload in info["parser"].feed(data):
                if opcode == 1:
                    try:
                        message = json.loads(payload.decode("utf-8"))
                    except ValueError:
                        message = {"invalid": True}
                    with info["lock"]:
                        info["received"].append(message)
                elif opcode == 8:
                    closed = True
        if rest:
            consume(rest)
        while not self._stop.is_set() and not closed:
            try:
                data = conn.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                break
            consume(data)
        try:
            conn.close()
        except OSError:
            pass

    def send_json(self, info, payload):
        info["conn"].sendall(encode_frame(json.dumps(payload, ensure_ascii=False).encode("utf-8"), mask=False))

    def latest(self):
        with self.lock:
            if not self.connections:
                return None
            return self.connections[-1]

    def wait_received(self, count, timeout=5.0):
        info = self.latest()
        wait_until(lambda: info is not None and len(info["received"]) >= count, timeout=timeout)
        with info["lock"]:
            return list(info["received"])


class FakeService:
    def __init__(self):
        self.sent = []
        self.notes = {"Messages": []}
        self.status_data = {"state": "ok", "childUid": "child-uid-1", "childName": "孩子甲", "allowSend": True}

    def status(self):
        return dict(self.status_data)

    def read_notes(self, **kwargs):
        return {"Messages": list(self.notes["Messages"])}

    def send(self, kind, *, allow, **kwargs):
        self.sent.append((kind, allow, kwargs))
        return {"SentAt": 1_798_000_000_000}


class FakeSettings:
    def __init__(self, onebot):
        self.onebot = dict(onebot)

    def get(self):
        return {"ai": {}, "onebot": dict(self.onebot)}


def note(mid, content, own=False, type_name="unknown", dt=0):
    return {"Id": mid, "IsOwn": own, "Content": content, "TypeName": type_name,
            "SendTime": 1_798_000_000_000 + dt, "ContentLength": len(content)}


def ws_config(port, **overrides):
    data = {"enabled": True, "mode": "ws_client", "apiUrl": f"ws://127.0.0.1:{port}/ws",
            "accessToken": "secret-token", "selfId": "123456", "eventUserId": "900001",
            "reportEnabled": False, "reportUserId": ""}
    data.update(overrides)
    return data


class WireFormatTests(unittest.TestCase):
    def test_accept_key_rfc_vector(self):
        self.assertEqual(ws_accept_key("dGhlIHNhbXBsZSBub25jZQ=="), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")

    def test_parse_ws_url(self):
        self.assertEqual(parse_ws_url("ws://192.0.2.10:6200/ws"), ("ws", "192.0.2.10", 6200, "/ws"))
        self.assertEqual(parse_ws_url("wss://example.com"), ("wss", "example.com", 443, "/ws"))
        self.assertEqual(parse_ws_url("ws://host:8080/ws?x=1"), ("ws", "host", 8080, "/ws?x=1"))
        for bad in ("", "http://x/ws", "ws://", "ws://host:bad/ws"):
            with self.assertRaises(onebot_ws.WSError, msg=bad):
                parse_ws_url(bad)

    def test_frames_roundtrip_lengths_and_fragmentation(self):
        for size in (0, 5, 125, 126, 70000):
            payload = bytes((i * 7 + 11) % 251 for i in range(size))
            for mask in (True, False):
                parser = FrameParser()
                frames = []
                raw = encode_frame(payload, mask=mask)
                for index in range(0, len(raw), 37):  # feed in small chunks
                    frames.extend(parser.feed(raw[index:index + 37]))
                self.assertEqual(frames, [(True, 1, payload)], (size, mask))
        parser = FrameParser()
        self.assertEqual(parser.feed(encode_frame("abc", fin=False, opcode=1)), [(False, 1, b"abc")])
        self.assertEqual(parser.feed(encode_frame("def", fin=True, opcode=0)), [(True, 0, b"def")])

    def test_probe_handshake_and_auth(self):
        server = FakeAstrBotServer(required_token="secret-token")
        self.addCleanup(server.close)
        latency = probe(server.url, self_id="123456", token="secret-token")
        self.assertIsInstance(latency, int)
        info = wait_until(server.latest)
        self.assertEqual((info["status"], info["path"]), (101, "/ws"))
        self.assertEqual(info["headers"]["x-self-id"], "123456")
        self.assertEqual(info["headers"]["x-client-role"].lower(), "universal")
        with self.assertRaises(onebot_ws.WSError):
            probe(server.url, self_id="1", token="wrong-token")
        bad = FakeAstrBotServer()
        self.addCleanup(bad.close)
        with self.assertRaises(OSError):
            probe("ws://127.0.0.1:1/ws", self_id="1")


class ReverseWsClientTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeAstrBotServer(required_token="secret-token")
        self.addCleanup(self.server.close)
        self.service = FakeService()
        self.settings = FakeSettings(ws_config(self.server.port))
        self.client = None
        self.addCleanup(self._stop_client)

    def _stop_client(self):
        if self.client is not None:
            self.client.stop()
            self.client.join(timeout=3)

    def _start(self, notes=None):
        if notes is not None:
            self.service.notes = {"Messages": notes}
        self.client = ReverseWsClient(self.service, self.settings, poll_interval=0.05)
        self.client.start()
        self.assertTrue(wait_until(self.client.is_connected, timeout=5))
        info = wait_until(self.server.latest, timeout=5)
        self.assertEqual((info["status"], info["path"]), (101, "/ws"))
        self.assertEqual(info["headers"]["authorization"], "Bearer secret-token")
        self.assertEqual(info["headers"]["x-self-id"], "123456")
        hello = self.server.wait_received(1, timeout=5)
        self.assertEqual((hello[0]["post_type"], hello[0]["meta_event_type"], hello[0]["sub_type"], hello[0]["self_id"]),
                         ("meta_event", "lifecycle", "connect", 123456))
        with info["lock"]:
            info["received"].clear()
        return info

    def test_baseline_then_push_new_child_notes_only(self):
        info = self._start(notes=[note("m1", "旧留言", dt=1000)])
        # wait for the baseline poll to happen
        self.assertTrue(wait_until(lambda: self.client._baseline_done, timeout=5))
        time.sleep(0.15)
        self.assertEqual(self.server.wait_received(0, timeout=0.1), [])
        with self.server.lock:
            self.service.notes = {"Messages": [
                note("m1", "旧留言", dt=1000),
                note("m2", "孩子的新留言", dt=2000),
                note("m3", "家长发的", own=True, dt=2500),
                note("m4", "5", type_name="emoji", dt=3000),
            ]}
        received = self.server.wait_received(2, timeout=5)
        self.assertEqual([r["post_type"] for r in received], ["message", "message"])
        first = received[0]
        self.assertEqual((first["self_id"], first["user_id"], first["message_type"], first["sub_type"]),
                         (123456, 900001, "private", "friend"))
        self.assertEqual(first["message"], [{"type": "text", "data": {"text": "孩子的新留言"}}])
        self.assertEqual(first["sender"]["nickname"], "孩子甲")
        self.assertEqual(received[1]["message"][0]["data"]["text"], "[孩子发来一个希沃内置表情]")
        time.sleep(0.15)
        self.assertEqual(len(info["received"]), 2)  # nothing for own notes / duplicates

    def test_answers_onebot_actions_with_echo(self):
        info = self._start()
        self.server.send_json(info, {"action": "get_status", "params": {}, "echo": {"seq": 1}})
        reply = self.server.wait_received(1, timeout=5)[0]
        self.assertEqual((reply["retcode"], reply["echo"], reply["data"]["online"]), (0, {"seq": 1}, True))
        self.server.send_json(info, {"action": "get_login_info", "params": {}, "echo": {"seq": 2}})
        reply = self.server.wait_received(2, timeout=5)[1]
        self.assertEqual((reply["retcode"], reply["echo"], reply["data"]["nickname"]), (0, {"seq": 2}, "seewo-bridge"))

        self.server.send_json(info, {"action": "send_private_msg", "echo": {"seq": 3},
                                     "params": {"user_id": 900001, "self_id": 123456,
                                                "message": [{"type": "text", "data": {"text": "回复内容"}}]}})
        reply = self.server.wait_received(3, timeout=5)[2]
        self.assertEqual((reply["retcode"], reply["echo"], reply["data"]["message_id"]),
                         (0, {"seq": 3}, 1_798_000_000_000))
        self.assertEqual(self.service.sent, [("text", True, {"text": "回复内容"})])

        self.server.send_json(info, {"action": "send_msg", "echo": {"seq": 4}, "params": {"message": "第二个回复"}})
        reply = self.server.wait_received(4, timeout=5)[3]
        self.assertEqual((reply["retcode"], reply["echo"]), (0, {"seq": 4}))
        self.assertEqual(self.service.sent[-1], ("text", True, {"text": "第二个回复"}))

        self.server.send_json(info, {"action": "no_such_action", "params": {}, "echo": {"seq": 5}})
        reply = self.server.wait_received(5, timeout=5)[4]
        self.assertEqual((reply["retcode"], reply["echo"]), (1404, {"seq": 5}))

    def test_disabling_setting_closes_connection(self):
        self._start()
        self.settings.onebot["enabled"] = False
        self.assertTrue(wait_until(lambda: not self.client.is_connected(), timeout=5))
        self.assertEqual(self.client.state()["connected"], False)


class IntegrationsWsTests(unittest.TestCase):
    def test_onebot_test_probes_handshake_only(self):
        server = FakeAstrBotServer(required_token="secret-token")
        self.addCleanup(server.close)
        data = {"ai": {}, "onebot": ws_config(server.port, selfId="123456")}
        result = integrations.onebot_test(data)
        self.assertEqual((result["ok"], result["status"]), (True, 101))
        info = wait_until(server.latest)
        self.assertEqual(info["headers"]["authorization"], "Bearer secret-token")
        self.assertNotEqual(info["headers"]["x-self-id"], "123456")  # never hijack the live client slot
        self.assertEqual(info["received"], [])  # no event submitted
        rejected = {"ai": {}, "onebot": ws_config(server.port, accessToken="wrong")}
        with self.assertRaises(integrations.IntegrationError) as err:
            integrations.onebot_test(rejected)
        self.assertIn("401", str(err.exception))
        self.assertNotIn("wrong", str(err.exception))

    def test_onebot_test_requires_ws_scheme(self):
        data = {"ai": {}, "onebot": ws_config(1, apiUrl="http://127.0.0.1:6200/ws")}
        with self.assertRaises(integrations.IntegrationError) as err:
            integrations.onebot_test(data)
        self.assertEqual(err.exception.kind, "config")

    def test_manual_report_rejected_in_ws_mode(self):
        data = {"ai": {}, "onebot": ws_config(6200)}
        with self.assertRaises(integrations.IntegrationError) as err:
            integrations.onebot_report(data, "[希沃留言] x")
        self.assertEqual(err.exception.kind, "config")


if __name__ == "__main__":
    unittest.main()
