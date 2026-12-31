"""Tests for AI/OneBot settings, integrations, OneBot v11 API and emoji assets."""

import http.client
import json
import threading
import unittest

import support
import test_seewo
from seewo_bridge import integrations, onebot_api
from seewo_bridge.http_api import BridgeHTTPServer
from seewo_bridge.service import BridgeService
from seewo_bridge.session import SessionStore
from seewo_bridge.settings import SettingsError, SettingsStore
from seewo_bridge.vault import generate_key

KEY = "test-access-key-0123456789abcdef"
AUTH = {"Authorization": "Bearer " + KEY}
JSON_TYPE = {"Content-Type": "application/json"}


def settings(**ai_overrides):
    onebot = {"enabled": False, "apiUrl": "", "accessToken": "", "reportEnabled": False, "reportUserId": ""}
    return {
        "ai": {"enabled": True, "baseUrl": "http://127.0.0.1:1/v1", "apiKey": "k", "model": "m", "systemPrompt": "s", **ai_overrides},
        "onebot": onebot,
    }


class SettingsStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = support.temp_dir()
        self.addCleanup(self.tmp.cleanup)
        self.key = generate_key()

    def test_defaults_view_masks_secrets(self):
        store = SettingsStore(self.tmp.name, self.key)
        view = store.view()
        self.assertEqual((view["ai"]["enabled"], view["onebot"]["enabled"]), (False, False))
        self.assertNotIn("apiKey", view["ai"])
        self.assertNotIn("accessToken", view["onebot"])
        self.assertFalse(view["aiReady"])

    def test_update_keeps_and_clears_secrets_and_encrypts(self):
        store = SettingsStore(self.tmp.name, self.key)
        store.update({"ai": {"enabled": True, "baseUrl": "https://example.com/v1/", "apiKey": "very-secret", "model": "gpt"}})
        blob = open(store.path, "rb").read()
        self.assertNotIn(b"very-secret", blob)
        view = store.view()
        self.assertEqual((view["ai"]["baseUrl"], view["ai"]["hasApiKey"], view["aiReady"]), ("https://example.com/v1", True, True))
        store.update({"ai": {"model": "other"}})  # omitting the key keeps it
        self.assertTrue(store.get()["ai"]["apiKey"] == "very-secret")
        store.update({"ai": {"apiKey": None}})
        self.assertEqual(store.get()["ai"]["apiKey"], "")
        store2 = SettingsStore(self.tmp.name, self.key)  # survives a reload
        self.assertEqual((store2.get()["ai"]["model"], store2.get()["ai"]["apiKey"]), ("other", ""))

    def test_onebot_mode_defaults_and_validation(self):
        store = SettingsStore(self.tmp.name, self.key)
        view = store.view()
        self.assertEqual((view["onebot"]["mode"], view["onebot"]["selfId"], view["onebot"]["eventUserId"]),
                         ("http_api", "", ""))
        store.update({"onebot": {"mode": "astrbot", "selfId": "3656023708", "eventUserId": "900001"}})
        self.assertEqual(store.get()["onebot"]["selfId"], "3656023708")
        self.assertEqual(SettingsStore(self.tmp.name, self.key).get()["onebot"]["mode"], "astrbot")
        with self.assertRaises(SettingsError):
            store.update({"onebot": {"mode": "bogus"}})
        # ws_client: ws:// URL accepted, HTTP URL rejected while enabled
        store.update({"onebot": {"mode": "ws_client", "enabled": True, "apiUrl": "ws://192.0.2.10:6200/ws"}})
        self.assertEqual(store.get()["onebot"]["apiUrl"], "ws://192.0.2.10:6200/ws")
        with self.assertRaises(SettingsError):
            store.update({"onebot": {"mode": "ws_client", "enabled": True, "apiUrl": "http://192.0.2.10:6200/ws"}})
        with self.assertRaises(SettingsError):
            store.update({"ai": {"baseUrl": "ws://example.com/v1"}})

    def test_initial_seeds_and_validation(self):
        store = SettingsStore(self.tmp.name, self.key, initial={"onebot": {"enabled": True, "apiUrl": "http://127.0.0.1:3000"}})
        self.assertTrue(store.get()["onebot"]["enabled"])
        for patch in ({"ai": {"baseUrl": "ftp://x"}}, {"ai": {"enabled": "yes", "baseUrl": 5}},
                      {"onebot": "x"}, [], {"ai": {"unknown": 1}}):
            if patch == {"ai": {"unknown": 1}}:
                store.update(patch)  # unknown keys are ignored on purpose
                continue
            with self.assertRaises(SettingsError, msg=str(patch)):
                store.update(patch)
        corrupted = SettingsStore(self.tmp.name, self.key)
        with open(corrupted.path, "wb") as handle:
            handle.write(b"not a sealed blob")
        with self.assertRaises(SettingsError):
            SettingsStore(self.tmp.name, self.key)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fake = test_seewo.FakeServer()
        self.addCleanup(self.fake.stop)
        self.fake.route("/v1/chat/completions", lambda m, b, h: (200, {"choices": [{"message": {"content": "你好呀"}}]}, {}))
        self.fake.route("/get_status", lambda m, b, h: (200, {"status": "ok", "retcode": 0, "data": {"online": True, "nickname": "bot"}}, {}))
        self.fake.route("/send_msg", lambda m, b, h: (200, {"status": "ok", "retcode": 0, "data": {"message_id": 42}}, {}))

    def config(self, **ai):
        data = settings(**ai)
        data["ai"]["baseUrl"] = self.fake.base + "/v1"
        data["onebot"] = {"enabled": True, "apiUrl": self.fake.base, "accessToken": "ob-secret", "reportEnabled": True, "reportUserId": "12345"}
        return data

    def test_ai_complete_and_test(self):
        data = self.config()
        self.assertEqual(integrations.ai_complete(data, [{"role": "user", "content": "hi"}]), "你好呀")
        result = integrations.ai_test(data)
        self.assertEqual((result["ok"], result["model"], result["sample"]), (True, "m", "你好呀"))
        self.assertIn("/v1/chat/completions", self.fake.requests[-1][0])
        payload = json.loads(self.fake.requests[-1][2])
        self.assertEqual(payload["model"], "m")
        self.assertNotIn("apiKey", payload)

    def test_ai_errors_and_config_guard(self):
        data = self.config()
        self.fake.route("/v1/chat/completions", lambda m, b, h: (401, {"error": {"message": "bad key"}}, {}))
        with self.assertRaises(integrations.IntegrationError) as err:
            integrations.ai_complete(data, [])
        self.assertEqual((err.exception.kind, err.exception.status), ("http", 401))
        self.assertNotIn("bad key", str(err.exception))
        self.fake.route("/v1/chat/completions", lambda m, b, h: (200, {"error": {"message": "quota"}}, {}))
        with self.assertRaises(integrations.IntegrationError):
            integrations.ai_complete(data, [])
        off = settings(enabled=False)
        with self.assertRaises(integrations.IntegrationError) as err:
            integrations.ai_complete(off, [])
        self.assertEqual(err.exception.kind, "config")

    def test_onebot_test_and_report(self):
        data = self.config()
        result = integrations.onebot_test(data)
        self.assertEqual((result["ok"], result["nickname"]), (True, "bot"))
        result = integrations.onebot_report(data, "[希沃留言] hi")
        self.assertEqual((result["ok"], result["messageId"]), (True, 42))
        payload = json.loads(self.fake.requests[-1][2])
        self.assertEqual((payload["user_id"], payload["message"]), (12345, "[希沃留言] hi"))
        self.fake.route("/get_status", lambda m, b, h: (200, {"status": "failed", "retcode": 1403, "message": "token"}, {}))
        with self.assertRaises(integrations.IntegrationError):
            integrations.onebot_call(data, "get_status")

    def test_build_reply_prompt(self):
        # API pages are chronological (oldest -> newest); the AI context must keep that order.
        messages = integrations.build_reply_prompt({"childName": "孩子甲"}, {"Messages": [
            {"IsOwn": True, "Content": "old", "HasResource": False},
            {"IsOwn": False, "Content": "new", "HasResource": False},
        ]}, "")
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("孩子甲：new", messages[1]["content"])
        self.assertTrue(messages[1]["content"].index("家长：old") < messages[1]["content"].index("孩子甲：new"))


class AstrBotModeTests(unittest.TestCase):
    """The aiocqhttp HTTP POST event endpoint (AstrBot) instead of a OneBot HTTP API."""

    def setUp(self):
        self.fake = test_seewo.FakeServer()
        self.addCleanup(self.fake.stop)
        self.fake.route("/", lambda m, b, h: (204, b"", {}))

    def config(self, **overrides):
        data = settings()
        data["onebot"] = {"enabled": True, "apiUrl": self.fake.base, "accessToken": "",
                         "reportEnabled": True, "reportUserId": "", "mode": "astrbot",
                         "selfId": "3656023708", "eventUserId": "900001", **overrides}
        return data

    def test_test_sends_only_a_lifecycle_meta_event(self):
        result = integrations.onebot_test(self.config())
        self.assertEqual((result["ok"], result["nickname"]), (True, "astrbot (aiocqhttp)"))
        path, method, body, _ = self.fake.requests[-1]
        event = json.loads(body)
        self.assertEqual((path, method), ("/", "POST"))
        self.assertEqual((event["post_type"], event["meta_event_type"], event["sub_type"], event["self_id"]),
                         ("meta_event", "lifecycle", "connect", 3656023708))
        self.assertNotIn("message", event)  # does not enter the LLM pipeline
        self.assertEqual(self.fake.headers_seen[-1].get("X-Self-ID"), "3656023708")

    def test_report_builds_private_message_event(self):
        result = integrations.onebot_report(self.config(), "[希沃留言] 孩子甲：你好", child_name="孩子甲")
        self.assertEqual((result["ok"], result["retcode"]), (True, 0))
        event = json.loads(self.fake.requests[-1][2])
        self.assertEqual((event["post_type"], event["message_type"], event["sub_type"]),
                         ("message", "private", "friend"))
        self.assertEqual((event["user_id"], event["sender"]["user_id"], event["sender"]["nickname"]),
                         (900001, 900001, "孩子甲"))
        self.assertEqual(event["message"], [{"type": "text", "data": {"text": "[希沃留言] 孩子甲：你好"}}])
        self.assertEqual(event["self_id"], 3656023708)

    def test_virtual_ids_are_generated_when_blank(self):
        data = self.config(selfId="", eventUserId="")
        integrations.onebot_report(data, "hi")
        event = json.loads(self.fake.requests[-1][2])
        self.assertIsInstance(event["self_id"], int)
        self.assertIsInstance(event["user_id"], int)
        self.assertEqual(self.fake.headers_seen[-1].get("X-Self-ID"), str(event["self_id"]))

    def test_http_error_is_reported(self):
        self.fake.route("/", lambda m, b, h: (400, {"message": "bad"}, {}))
        with self.assertRaises(integrations.IntegrationError) as err:
            integrations.onebot_test(self.config())
        self.assertEqual(err.exception.status, 400)


class OneBotApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = support.temp_dir()
        self.addCleanup(self.tmp.cleanup)
        self.store = SessionStore(self.tmp.name, generate_key())
        self.store.load()
        self.fake = support.FakeSeewo()

    def service(self, **kwargs):
        return BridgeService(self.store, self.fake, **kwargs)

    def test_read_actions(self):
        service = self.service()
        self.assertEqual(onebot_api.handle(service, "get_status", {})["retcode"], 0)
        self.assertFalse(onebot_api.handle(service, "get_status", {})["data"]["online"])
        self.assertEqual(onebot_api.handle(service, "get_version_info", {})["data"]["protocol_version"], "v11")
        self.assertEqual(onebot_api.handle(service, "get_login_info", {})["data"]["nickname"], "seewo-bridge")
        self.assertFalse(onebot_api.handle(service, "can_send_image", {})["data"]["yes"])
        self.assertEqual(onebot_api.handle(service, "unknown", {})["retcode"], onebot_api.RETCODE_UNSUPPORTED)

    def test_send_msg_maps_to_service(self):
        service = self.service(allow_send=True, send_min_interval=0.0)
        service.accept_session(support.session_payload())
        self.assertEqual(onebot_api.handle(service, "send_msg", {"message": "hi"})["retcode"], 0)
        self.assertEqual(self.fake.send_calls[-1][1]["content"], "hi")
        self.assertEqual(onebot_api.handle(service, "send_private_msg", {"message": [{"type": "text", "data": {"text": "a"}}, "b"]})["retcode"], 0)
        self.assertEqual(self.fake.send_calls[-1][1]["content"], "ab")
        self.assertEqual(onebot_api.handle(service, "send_msg", {"message": 5})["retcode"], 100)
        off = self.service()
        self.assertEqual(onebot_api.handle(off, "send_msg", {"message": "hi"})["retcode"], 100)
        self.assertEqual(len(self.fake.send_calls), 2)


class HttpIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = support.temp_dir()
        self.addCleanup(self.tmp.cleanup)
        self.key = generate_key()
        self.store = SessionStore(self.tmp.name, self.key)
        self.store.load()
        self.settings = SettingsStore(self.tmp.name, self.key)
        self.fake = support.FakeSeewo()
        self.stub = test_seewo.FakeServer()
        self.addCleanup(self.stub.stop)
        self.stub.route("/v1/chat/completions", lambda m, b, h: (200, {"choices": [{"message": {"content": "AI 回复"}}]}, {}))
        self.stub.route("/get_status", lambda m, b, h: (200, {"status": "ok", "retcode": 0, "data": {"online": True, "nickname": "bot"}}, {}))
        self.stub.route("/send_msg", lambda m, b, h: (200, {"status": "ok", "retcode": 0, "data": {"message_id": 7}}, {}))
        self.service = BridgeService(self.store, self.fake, allow_send=True, send_min_interval=0.0)
        self.server = BridgeHTTPServer(("127.0.0.1", 0), service=self.service, settings=self.settings,
                                       access_key=KEY, max_json_bytes=4096, max_body_bytes=200 * 1024)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host, self.port = self.server.server_address
        self.addCleanup(self._stop)

    def _stop(self):
        self.service.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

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
        return self.request("POST", "/api/session", body=json.dumps(support.session_payload()).encode(), headers={**AUTH, **JSON_TYPE})

    def post(self, path, payload=None, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        return self.request("POST", path, body=body, headers={**AUTH, **JSON_TYPE, **(headers or {})})

    def configure(self):
        return self.post("/api/settings", {
            "ai": {"enabled": True, "baseUrl": self.stub.base + "/v1", "apiKey": "ai-secret", "model": "stub-model"},
            "onebot": {"enabled": True, "apiUrl": self.stub.base, "accessToken": "ob-secret",
                       "reportEnabled": True, "reportUserId": "12345"},
        })

    def test_emoji_assets_and_catalog(self):
        status, _, headers, data = self.request("GET", "/emoji/1.png")
        self.assertEqual((status, headers["content-type"]), (200, "image/png"))
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(self.request("GET", "/emoji/24.png")[0], 200)
        self.assertEqual(self.request("GET", "/emoji/25.png")[0], 404)
        status, payload, _, _ = self.request("GET", "/api/emoji", headers=AUTH)
        self.assertEqual((status, len(payload["Emojis"]), payload["Emojis"][0]["Text"], payload["Emojis"][0]["Url"]),
                         (200, 24, "OK", "/emoji/1.png"))
        self.assertEqual(self.request("GET", "/api/emoji")[0], 401)

    def test_settings_roundtrip_masks_secrets(self):
        status, payload, _, data = self.request("GET", "/api/settings", headers=AUTH)
        self.assertEqual(status, 200)
        self.assertFalse(payload["ai"]["hasApiKey"])
        status, payload, _, data = self.configure()
        self.assertEqual(status, 200)
        self.assertTrue(payload["Settings"]["ai"]["hasApiKey"])
        self.assertNotIn(b"ai-secret", data)
        self.assertNotIn(b"ob-secret", data)
        status, payload, _, data = self.request("GET", "/api/settings", headers=AUTH)
        self.assertEqual((payload["ai"]["model"], payload["aiReady"], payload["onebotReady"]), ("stub-model", True, True))
        self.assertNotIn(b"ai-secret", data)
        self.assertEqual(self.post("/api/settings", {"ai": {"baseUrl": "ftp://bad"}})[0], 400)

    def test_settings_tests_ai_generate_and_report(self):
        self.accept()
        self.configure()
        status, payload, _, _ = self.post("/api/settings/test/ai")
        self.assertEqual((status, payload["Result"]["ok"], payload["Result"]["model"]), (200, True, "stub-model"))
        status, payload, _, _ = self.post("/api/settings/test/onebot")
        self.assertEqual((status, payload["Result"]["nickname"]), (200, "bot"))
        status, payload, _, data = self.post("/api/ai/generate")
        self.assertEqual((status, payload["Text"], payload["Model"]), (200, "AI 回复", "stub-model"))
        self.fake.items = [
            support.sample_item(id="old", senderUid="child", content="旧留言", sendTime=1_700_000_000_000),
            support.sample_item(id="new", senderUid="child", content="新留言", sendTime=1_800_000_000_000),
        ]
        status, payload, _, data = self.post("/api/onebot/report")
        self.assertEqual((status, payload["Success"], payload["Characters"] > 0), (200, True, True))
        message = json.loads(self.stub.requests[-1][2])["message"]
        self.assertIn("新留言", message)
        self.assertNotIn("旧留言", message)
        self.assertNotIn("新留言", data.decode("utf-8"))  # the reply never echoes the body

    def test_astrbot_mode_http(self):
        self.accept()
        self.fake.items = [support.sample_item(id="m1", senderUid="child", content="孩子说的话")]
        self.stub.route("/", lambda m, b, h: (204, b"", {}))
        status, payload, _, _ = self.post("/api/settings", {"onebot": {
            "enabled": True, "apiUrl": self.stub.base, "mode": "astrbot",
            "selfId": "3656023708", "eventUserId": "900001", "reportEnabled": True}})
        self.assertEqual(status, 200)
        self.assertEqual(payload["Settings"]["onebot"]["mode"], "astrbot")
        self.assertEqual(self.post("/api/settings", {"onebot": {"mode": "bogus"}})[0], 400)
        status, payload, _, _ = self.post("/api/settings/test/onebot")
        self.assertEqual((status, payload["Result"]["nickname"]), (200, "astrbot (aiocqhttp)"))
        self.assertEqual(json.loads(self.stub.requests[-1][2])["post_type"], "meta_event")
        status, payload, _, data = self.post("/api/onebot/report")
        self.assertEqual((status, payload["Success"]), (200, True))
        event = json.loads(self.stub.requests[-1][2])
        self.assertEqual((event["post_type"], event["message_type"], event["user_id"]),
                         ("message", "private", 900001))
        self.assertIn("孩子说的话", event["message"][0]["data"]["text"])
        self.assertNotIn("孩子说的话", data.decode("utf-8"))
        self.assertEqual(self.request("GET", "/api/settings", headers=AUTH)[1]["lastReport"]["ok"], True)

    def test_onebot_v11_endpoints(self):
        self.accept()
        status, payload, _, _ = self.request("GET", "/get_status")
        self.assertEqual(status, 401)
        status, payload, _, _ = self.post("/get_status")
        self.assertEqual((status, payload["retcode"], payload["data"]["online"]), (200, 0, True))
        self.assertEqual(self.post("/get_login_info")[1]["retcode"], 0)
        self.assertEqual(len(self.post("/get_friend_list")[1]["data"]), 1)
        status, payload, _, _ = self.post("/send_msg", {"message": "hi"})
        self.assertEqual((status, payload["retcode"]), (200, 0))
        self.assertEqual(self.fake.send_calls[-1][1]["content"], "hi")
        self.assertEqual(self.post("/send_msg", {"message": ""})[1]["retcode"], 100)
        self.assertEqual(self.request("POST", "/get_status", body=b"", headers=AUTH)[1]["retcode"], 0)


if __name__ == "__main__":
    unittest.main()
