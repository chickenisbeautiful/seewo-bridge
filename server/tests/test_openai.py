"""Tests for the OpenAI-compatible facade (pure helpers + real HTTP endpoints)."""

import http.client
import json
import threading
import unittest

import support
from seewo_bridge import openai_api
from seewo_bridge.http_api import BridgeHTTPServer
from seewo_bridge.service import BridgeService
from seewo_bridge.session import SessionStore
from seewo_bridge.vault import generate_key

KEY = "test-access-key-0123456789abcdef"
AUTH = {"Authorization": "Bearer " + KEY}
JSON_TYPE = {"Content-Type": "application/json"}


def fake_status(**overrides):
    status = {"state": "ok", "childName": "孩子甲", "version": "1.0.0"}
    status.update(overrides)
    return status


def fake_page(rows, **overrides):
    page = {"Success": True, "Page": 1, "PageSize": 20, "ReturnedCount": len(rows),
            "Messages": rows, "ContentShown": False, "Cached": False, "FetchedAt": 1}
    page.update(overrides)
    return page


def row(**overrides):
    item = {"Id": "m1", "TypeName": "text", "SendTime": 1_797_752_234_000, "IsOwn": False,
            "ContentLength": 11, "HasResource": False, "Content": "secret-body", "SenderName": "孩子甲"}
    item.update(overrides)
    return item


class PureTests(unittest.TestCase):
    def test_models_shape(self):
        payload = openai_api.models()
        self.assertEqual(payload["object"], "list")
        self.assertEqual([item["id"] for item in payload["data"]], list(openai_api.MODELS))
        for item in payload["data"]:
            self.assertEqual((item["object"], item["owned_by"]), ("model", "seewo-bridge"))
            self.assertIsInstance(item["created"], int)

    def test_parse_request_defaults_and_extensions(self):
        request = openai_api.parse_request({"model": "seewo-notes", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual((request.model, request.stream, request.with_content, request.send), ("seewo-notes", False, False, False))
        self.assertEqual((request.outgoing, request.page_size, request.max_items, request.prompt_chars), ("hi", 20, 20, 2))
        self.assertFalse(request.include_usage)
        request = openai_api.parse_request({
            "model": "seewo-notes-content", "stream": True,
            "messages": [{"role": "system", "content": "s"},
                         {"role": "user", "content": [{"type": "text", "text": "first"}]},
                         {"role": "user", "content": "last"}],
            "seewo_send": True, "seewo_page_size": 5, "seewo_max_items": 3, "seewo_refresh": True,
            "stream_options": {"include_usage": True},
        })
        self.assertEqual((request.with_content, request.send, request.outgoing), (True, True, "last"))
        self.assertEqual((request.page_size, request.max_items, request.refresh, request.include_usage), (5, 3, True, True))
        self.assertEqual(openai_api.parse_request({"model": "x", "messages": [], "seewo_content": True}).with_content, True)

    def test_parse_request_rejects_bad_bodies(self):
        for payload in ([], {"messages": []}, {"model": "", "messages": []}, {"model": "x", "messages": "no"},
                        {"model": "x", "messages": ["no"]}, {"model": "x", "messages": [], "seewo_page_size": 101},
                        {"model": "x", "messages": [], "seewo_max_items": "many"}):
            with self.assertRaises(openai_api.ChatError, msg=str(payload)):
                openai_api.parse_request(payload)

    def test_format_notes_privacy_and_sanitizing(self):
        rows = [row(), row(Id="m2", IsOwn=True, TypeName="image", HasResource=True, Content="", SenderName="")]
        meta = openai_api.format_notes(fake_status(), fake_page(rows), max_items=20, with_content=False)
        self.assertNotIn("secret-body", meta)
        self.assertIn("正文已隐藏", meta)
        self.assertIn("孩子姓名：孩子甲", meta)
        self.assertIn("我 → 孩子 | 图片", meta)
        body = openai_api.format_notes(fake_status(), fake_page(rows, ContentShown=True), max_items=1, with_content=True)
        self.assertIn("secret-body", body)
        self.assertIn("发送者：孩子甲", body)
        self.assertEqual(body.count("- ["), 1)
        dirty = openai_api.format_notes(fake_status(), fake_page([row(Content="a\x00b\nc")]), max_items=20, with_content=True)
        self.assertNotIn("\x00", dirty)
        self.assertIn("a b c", dirty)

    def test_completion_and_stream_events(self):
        request = openai_api.parse_request({"model": "seewo-notes", "messages": [{"role": "user", "content": "hello"}]})
        done = openai_api.completion(request, fake_status(), fake_page([row()]), completion_id="chatcmpl-test", created=1)
        self.assertEqual((done["id"], done["object"], done["created"], done["model"]), ("chatcmpl-test", "chat.completion", 1, "seewo-notes"))
        self.assertEqual(done["choices"][0]["message"]["role"], "assistant")
        self.assertEqual(done["choices"][0]["finish_reason"], "stop")
        self.assertEqual(set(done["usage"]), {"prompt_tokens", "completion_tokens", "total_tokens"})
        self.assertEqual(done["seewo"]["returnedCount"], 1)
        self.assertFalse(done["seewo"]["sent"])
        events = openai_api.stream_events(request, fake_status(), fake_page([row()]), completion_id="chatcmpl-test", created=1)
        self.assertEqual(events[-1], b"data: [DONE]\n\n")
        chunks = [json.loads(event[6:]) for event in events if event.startswith(b"data: {")]
        self.assertTrue(all(chunk["object"] == "chat.completion.chunk" for chunk in chunks))
        self.assertEqual(chunks[0]["choices"][0]["delta"]["role"], "assistant")
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")
        text = "".join(chunk["choices"][0]["delta"].get("content", "") for chunk in chunks)
        self.assertEqual(text, done["choices"][0]["message"]["content"])
        request = openai_api.parse_request({"model": "x", "messages": [], "stream": True, "stream_options": {"include_usage": True}})
        events = openai_api.stream_events(request, fake_status(), fake_page([]))
        self.assertIn(b'"usage"', events[-2])

    def test_error_payload_types(self):
        self.assertEqual(openai_api.error_payload("unauthorized", "x", 401)["error"]["type"], "authentication_error")
        self.assertEqual(openai_api.error_payload("rate_limited", "x", 429)["error"]["type"], "rate_limit_error")
        self.assertEqual(openai_api.error_payload("seewo_error", "x", 502)["error"]["type"], "api_error")
        self.assertEqual(openai_api.error_payload("invalid_request", "x", 400)["error"]["code"], "invalid_request")


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = support.temp_dir()
        self.addCleanup(self.tmp.cleanup)
        self.store = SessionStore(self.tmp.name, generate_key())
        self.store.load()
        self.fake = support.FakeSeewo()
        self.server = None

    def tearDown(self):
        if self.server is not None:
            self.service.stop()
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)

    def start(self, **service_kwargs):
        service_kwargs.setdefault("send_min_interval", 0.0)
        self.service = BridgeService(self.store, self.fake, **service_kwargs)
        self.server = BridgeHTTPServer(("127.0.0.1", 0), service=self.service, access_key=KEY,
                                       max_json_bytes=4096, max_body_bytes=200 * 1024)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host, self.port = self.server.server_address

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=10)
        try:
            connection.request(method, path, body=body, headers=dict(headers or {}))
            response = connection.getresponse()
            data = response.read()
            out = {name.lower(): value for name, value in response.getheaders()}
            status = response.status
        finally:
            connection.close()
        try:
            payload = json.loads(data) if data else None
        except ValueError:
            payload = None
        return status, payload, out, data

    def accept(self):
        return self.request("POST", "/api/session", body=json.dumps(support.session_payload()).encode(),
                            headers={**AUTH, **JSON_TYPE})

    def chat(self, payload, headers=None):
        return self.request("POST", "/v1/chat/completions", body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                            headers={**AUTH, **JSON_TYPE, **(headers or {})})

    # -- models and auth -----------------------------------------------------------
    def test_models_requires_bearer_and_uses_openai_errors(self):
        self.start()
        status, payload, headers, _ = self.request("GET", "/v1/models")
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["type"], "authentication_error")
        self.assertIn("Bearer", headers["www-authenticate"])
        status, payload, _, _ = self.request("GET", "/v1/models", headers=AUTH)
        self.assertEqual((status, payload["object"]), (200, "list"))
        self.assertEqual([item["id"] for item in payload["data"]], list(openai_api.MODELS))
        self.assertEqual(self.request("HEAD", "/v1/models", headers=AUTH)[0], 200)
        self.assertEqual(self.request("GET", "/v1/nope", headers=AUTH)[1]["error"]["type"], "invalid_request_error")
        status, payload, headers, _ = self.request("POST", "/v1/models", body=b"", headers=AUTH)
        self.assertEqual((status, headers["allow"]), (405, "GET, HEAD"))

    # -- chat completions ----------------------------------------------------------
    def test_completion_metadata_only_by_default(self):
        self.start()
        self.accept()
        self.fake.items = [support.sample_item(id="m1", content="private-body"),
                           support.sample_item(id="m2", senderUid="child", senderName="孩子乙", content="from-child")]
        status, payload, _, _ = self.chat({"model": "seewo-notes", "messages": [{"role": "user", "content": "看看留言"}]})
        self.assertEqual(status, 200)
        self.assertEqual((payload["object"], payload["model"]), ("chat.completion", "seewo-notes"))
        self.assertTrue(payload["id"].startswith("chatcmpl-"))
        self.assertIsInstance(payload["created"], int)
        message = payload["choices"][0]["message"]
        self.assertEqual(message["role"], "assistant")
        self.assertNotIn("private-body", message["content"])
        self.assertNotIn("from-child", message["content"])
        self.assertIn("正文已隐藏", message["content"])
        self.assertEqual(payload["seewo"]["childName"], "孩子乙")
        self.assertEqual(payload["seewo"]["returnedCount"], 2)
        self.assertFalse(payload["seewo"]["sent"])
        self.assertFalse(payload["seewo"]["contentShown"])
        self.assertEqual(payload["usage"]["total_tokens"],
                         payload["usage"]["prompt_tokens"] + payload["usage"]["completion_tokens"])

    def test_completion_content_model_and_extensions(self):
        self.start()
        self.accept()
        self.fake.items = [support.sample_item(id="m1", content="private-body")]
        status, payload, _, _ = self.chat({"model": "seewo-notes-content", "messages": [{"role": "user", "content": "hi"}],
                                           "seewo_page_size": 5, "seewo_max_items": 1, "seewo_refresh": True})
        self.assertEqual(status, 200)
        self.assertIn("private-body", payload["choices"][0]["message"]["content"])
        self.assertTrue(payload["seewo"]["contentShown"])
        self.assertEqual(self.fake.notes_calls[-1][1]["pageSize"], 5)
        status, payload, _, _ = self.chat({"model": "anything-else", "messages": [], "seewo_content": True})
        self.assertEqual(status, 200)
        self.assertTrue(payload["seewo"]["contentShown"])

    def test_stream_is_chunked_sse_with_done(self):
        self.start()
        self.accept()
        self.fake.items = [support.sample_item(id="m1", content="private-body")]
        status, _, headers, data = self.chat({"model": "seewo-notes", "messages": [{"role": "user", "content": "hi"}],
                                              "stream": True, "stream_options": {"include_usage": True}})
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("text/event-stream"))
        sse = data.decode("utf-8")
        self.assertTrue(sse.endswith("data: [DONE]\n\n"))
        chunks = [json.loads(line[6:]) for line in sse.splitlines() if line.startswith("data: {")]
        self.assertGreater(len(chunks), 3)
        self.assertEqual(chunks[0]["choices"][0]["delta"]["role"], "assistant")
        self.assertEqual(chunks[-1]["choices"], [])
        self.assertIn("usage", chunks[-1])
        self.assertIn("stop", [chunk["choices"][0]["finish_reason"] for chunk in chunks if chunk["choices"]])
        self.assertIn("正文已隐藏", "".join(chunk["choices"][0]["delta"].get("content", "") for chunk in chunks if chunk["choices"]))

    # -- optional send extension ---------------------------------------------------
    def test_send_extension_needs_explicit_switch_on_both_sides(self):
        self.start()
        self.accept()
        status, payload, _, _ = self.chat({"model": "seewo-notes", "messages": [{"role": "user", "content": "hi"}],
                                           "seewo_send": True})
        self.assertEqual((status, payload["error"]["code"]), (403, "not_allowed"))
        self.assertEqual(self.fake.send_calls, [])

    def test_send_extension_delivers_the_last_user_message(self):
        self.start(allow_send=True)
        self.accept()
        status, payload, _, _ = self.chat({"model": "seewo-notes", "messages": [
            {"role": "system", "content": "you are a tester"},
            {"role": "user", "content": "old"}, {"role": "user", "content": "测试消息，请忽略"}],
            "seewo_send": True})
        self.assertEqual(status, 200)
        self.assertTrue(payload["seewo"]["sent"])
        self.assertEqual(self.fake.send_calls[-1][1]["content"], "测试消息，请忽略")
        self.assertEqual(self.fake.send_calls[-1][1]["type"], 1)
        status, payload, _, _ = self.chat({"model": "seewo-notes", "messages": [], "seewo_send": True})
        self.assertEqual((status, payload["error"]["code"]), (400, "invalid_request"))

    # -- error shape and unchanged /api --------------------------------------------
    def test_openai_error_shape_and_api_unchanged(self):
        self.start()
        status, payload, _, _ = self.chat({"model": "seewo-notes", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual((status, payload["error"]["code"]), (409, "no_session"))
        self.assertEqual(payload["error"]["type"], "invalid_request_error")
        for body, code in ((b"{not json", "invalid_json"),
                           (json.dumps({"messages": []}).encode(), "invalid_request"),
                           (json.dumps({"model": "x", "messages": "no"}).encode(), "invalid_request")):
            status, payload, _, _ = self.request("POST", "/v1/chat/completions", body=body, headers={**AUTH, **JSON_TYPE})
            self.assertEqual(status, 400)
            self.assertEqual(payload["error"]["code"], code)
            self.assertNotIn("detail", payload["error"])
        status, payload, _, _ = self.request("GET", "/api/status", headers=AUTH)
        self.assertEqual((status, payload["service"]), (200, "seewo-bridge"))
        self.assertEqual(self.request("GET", "/api/status")[1]["error"]["code"], "unauthorized")


if __name__ == "__main__":
    unittest.main()
