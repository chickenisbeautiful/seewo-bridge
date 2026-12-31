import http.client
import json
import threading
import unittest

import support
from seewo_bridge import __version__
from seewo_bridge.config import ConfigError, load_config
from seewo_bridge.http_api import BridgeHTTPServer
from seewo_bridge.seewo import build_upload_multipart
from seewo_bridge.seewo import SeewoError
from seewo_bridge.service import STATE_NEEDS_RELOGIN, STATE_NO_SESSION, STATE_OK, BridgeService
from seewo_bridge.session import SessionStore
from seewo_bridge.vault import generate_key

KEY = "test-access-key-0123456789abcdef"
AUTH = {"Authorization": "Bearer " + KEY}
JSON_TYPE = {"Content-Type": "application/json"}
AUTH_401 = SeewoError("auth", "HTTP 401: session rejected", http_status=401)


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = support.temp_dir()
        self.addCleanup(self.tmp.cleanup)
        self.store = SessionStore(self.tmp.name, generate_key())
        self.store.load()
        self.fake = support.FakeSeewo()
        self.server = None
        self.thread = None

    def tearDown(self):
        if self.server is not None:
            self.service.stop()
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)

    def start(self, **service_kwargs):
        service_kwargs.setdefault("send_min_interval", 2.0)
        self.service = BridgeService(self.store, self.fake, **service_kwargs)
        self.server = BridgeHTTPServer(
            ("127.0.0.1", 0), service=self.service, access_key=KEY, max_json_bytes=4096, max_body_bytes=200 * 1024
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host, self.port = self.server.server_address
        return self.service

    def request(self, method, path, body=None, headers=None, conn=None):
        connection = conn or http.client.HTTPConnection(self.host, self.port, timeout=10)
        connection.request(method, path, body=body, headers=dict(headers or {}))
        response = connection.getresponse()
        data = response.read()
        headers_out = {name.lower(): value for name, value in response.getheaders()}
        status = response.status
        if conn is None:
            connection.close()
        try:
            payload = json.loads(data) if data else None
        except ValueError:
            payload = None
        return status, payload, headers_out, data

    def accept(self):
        return self.request("POST", "/api/session", body=json.dumps(support.session_payload()).encode(), headers={**AUTH, **JSON_TYPE})

    # -- static, health, auth -----------------------------------------------------
    def test_static_and_health_need_no_auth(self):
        self.start()
        status, _, headers, data = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("text/html"))
        self.assertIn("default-src 'self'", headers["content-security-policy"])
        self.assertEqual(headers["cache-control"], "no-cache")
        self.assertEqual(headers["server"], "seewo-bridge/" + __version__)
        self.assertIn("希沃亲情留言".encode("utf-8"), data)
        for path, mime in (("/app.js", "application/javascript"), ("/style.css", "text/css")):
            status, _, headers, _ = self.request("GET", path)
            self.assertEqual((status, headers["content-type"].split(";")[0]), (200, mime))
        status, _, _, data = self.request("HEAD", "/app.js")
        self.assertEqual((status, data), (200, b""))
        status, payload, _, _ = self.request("GET", "/healthz")
        self.assertEqual((status, payload["ok"], payload["state"], payload["version"]), (200, True, STATE_NO_SESSION, __version__))
        self.assertEqual(self.request("GET", "/favicon.ico")[0], 404)

    def test_dashboard_marks_json_bodies(self):
        # fetch() sends string bodies as text/plain, which /api/send rejects with 415.
        # The dashboard must set application/json for strings and leave FormData alone.
        self.start()
        status, _, _, data = self.request("GET", "/app.js")
        self.assertEqual(status, 200)
        script = data.decode("utf-8")
        self.assertIn("typeof options.body === 'string'", script)
        self.assertIn("init.headers['Content-Type'] = 'application/json'", script)
        self.assertIn("form.append('file', file, file.name)", script)  # multipart uploads must include the file part
        _, _, _, html = self.request("GET", "/")
        page = html.decode("utf-8")
        self.assertIn('id="onebotMode"', page)
        self.assertIn('value="ws_client"', page)
        self.assertIn('id="astrbotFields"', page)
        self.assertIn("updateOnebotMode", script)
        self.assertIn("ws_client", script)

    def test_dashboard_defaults_and_chronology(self):
        # Bodies are shown by default, and notes pages (oldest -> newest) are rendered
        # in that order so the latest note sits at the bottom of the chat pane.
        self.start()
        _, _, _, html = self.request("GET", "/")
        _, _, _, js = self.request("GET", "/app.js")
        page, script = html.decode("utf-8"), js.decode("utf-8")
        self.assertIn('id="showContent" checked', page)
        self.assertIn("showContent: true", script)
        self.assertIn("var anchor = older ? box.firstChild : null;", script)
        self.assertIn("box.insertBefore(item, anchor)", script)
        self.assertNotIn("rows.slice().reverse()", script)

    def test_api_requires_bearer(self):
        self.start()
        status, payload, headers, _ = self.request("GET", "/api/status")
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], "unauthorized")
        self.assertIn("Bearer", headers["www-authenticate"])
        self.assertEqual(self.request("GET", "/api/status", headers={"Authorization": "Bearer wrong"})[0], 401)
        self.assertEqual(self.request("GET", "/api/status", headers={"Authorization": "Basic abc"})[0], 401)
        self.assertEqual(self.request("POST", "/api/session", body=b"{}", headers=JSON_TYPE)[0], 401)
        self.assertEqual(self.request("DELETE", "/api/session")[0], 401)

    def test_unknown_and_wrong_method(self):
        self.start()
        self.assertEqual(self.request("GET", "/api/nope", headers=AUTH)[0], 404)
        self.assertEqual(self.request("GET", "/nowhere", headers=AUTH)[0], 404)
        status, payload, headers, _ = self.request("POST", "/api/status", body=b"", headers=AUTH)
        self.assertEqual((status, payload["error"]["code"], headers["allow"]), (405, "method_not_allowed", "GET"))
        self.assertEqual(self.request("GET", "/api/send", headers=AUTH)[0], 405)
        self.assertEqual(self.request("POST", "/api/status", body=b"", headers=AUTH)[1]["error"]["message"].count("GET"), 1)

    # -- session -------------------------------------------------------------------
    def test_session_lifecycle(self):
        self.start()
        body = json.dumps(support.session_payload()).encode()
        status, payload, _, _ = self.request("POST", "/api/session", body=body, headers={**AUTH, **JSON_TYPE})
        self.assertEqual(status, 200)
        self.assertEqual((payload["Success"], payload["Changed"], payload["Status"]["state"]), (True, True, STATE_OK))
        _, payload, _, _ = self.request("GET", "/api/status", headers=AUTH)
        self.assertEqual(
            (payload["state"], payload["hasSession"], payload["childUid"], payload["allowSend"], payload["version"]),
            (STATE_OK, True, support.CHILD, False, __version__),
        )
        self.assertIn("childName", payload)
        self.assertEqual(payload["localCookieExpiresAt"], support.session_payload()["expiresAtMs"])
        _, payload, _, _ = self.request("POST", "/api/session", body=body, headers={**AUTH, **JSON_TYPE})
        self.assertFalse(payload["Changed"])  # heartbeat
        self.assertEqual(self.request("POST", "/api/session", body=b"{not json", headers={**AUTH, **JSON_TYPE})[0], 400)
        too_big = b'{"token":"' + b"a" * 5000 + b'"}'
        self.assertEqual(self.request("POST", "/api/session", body=too_big, headers={**AUTH, **JSON_TYPE})[0], 413)
        status, payload, _, _ = self.request("POST", "/api/session", body=b'{"token":"x"}', headers={**AUTH, **JSON_TYPE})
        self.assertEqual((status, payload["error"]["code"]), (400, "invalid_session"))
        self.assertEqual(self.request("POST", "/api/probe", body=b"", headers=AUTH)[1]["Status"]["state"], STATE_OK)
        self.assertEqual(self.request("DELETE", "/api/session", headers=AUTH)[0], 200)
        status, payload, _, _ = self.request("GET", "/api/messages", headers=AUTH)
        self.assertEqual((status, payload["error"]["code"]), (409, "no_session"))
        self.assertEqual(self.request("GET", "/healthz")[1]["state"], STATE_NO_SESSION)

    # -- messages ------------------------------------------------------------------
    def test_messages(self):
        self.start()
        self.accept()
        self.fake.items = [support.sample_item(id=f"m{i}", content=f"c{i}") for i in range(30)]
        status, payload, _, _ = self.request("GET", "/api/messages", headers=AUTH)
        self.assertEqual((status, payload["ReturnedCount"], payload["Page"]), (200, 20, 1))
        self.assertNotIn("Content", payload["Messages"][0])
        self.assertEqual(payload["Messages"][0]["TypeName"], "text")
        _, payload, _, _ = self.request("GET", "/api/messages?page=2&pageSize=5&content=1", headers=AUTH)
        self.assertEqual((payload["ReturnedCount"], payload["Messages"][0]["Content"]), (5, "c5"))
        for query in ("page=0", "pageSize=0", "pageSize=101", "page=abc"):
            status, payload, _, _ = self.request(f"GET", f"/api/messages?{query}", headers=AUTH)
            self.assertEqual((status, payload["error"]["code"]), (400, "invalid_request"), query)
        self.fake.notes_error = AUTH_401
        status, payload, _, _ = self.request("GET", "/api/messages?refresh=1", headers=AUTH)
        self.assertEqual((status, payload["error"]["code"], payload["error"]["detail"]["kind"]), (502, "seewo_auth", "auth"))
        self.assertEqual(self.request("GET", "/api/status", headers=AUTH)[1]["state"], STATE_NEEDS_RELOGIN)

    # -- sending -------------------------------------------------------------------
    def test_send_json(self):
        service = self.start(allow_send=True)
        self.accept()
        self.assertEqual(self.request("GET", "/api/status", headers=AUTH)[1]["allowSend"], True)

        def send(raw):
            return self.request("POST", "/api/send", body=raw, headers={**AUTH, **JSON_TYPE})

        status, payload, _, _ = send(b'{"type":"text","text":"hi","allowSend":true}')
        self.assertEqual((status, payload["Success"], payload["Kind"]), (200, True, "text"))
        status, payload, headers, _ = send(b'{"type":"emoji","emojiId":"3","allowSend":true}')
        self.assertEqual((status, payload["error"]["code"], headers.get("retry-after")), (429, "rate_limited", "2"))  # too fast
        service._last_send_monotonic = 0.0
        status, payload, _, _ = send(b'{"type":"emoji","emojiId":"3","allowSend":true}')
        self.assertEqual((status, payload["Kind"]), (200, "emoji"))
        service._last_send_monotonic = 0.0
        status, payload, _, _ = send(b'{"type":"text","text":"hi","allowSend":false}')
        self.assertEqual((status, payload["error"]["code"]), (403, "not_allowed"))
        for raw in (b'{"type":"image","allowSend":true}', b'{"type":"text","text":"","allowSend":true}', b'{"type":"emoji","emojiId":"99","allowSend":true}', b"[]"):
            status, payload, _, _ = send(raw)
            self.assertEqual((status, payload["error"]["code"]), (400, "invalid_request"), raw)
        status, payload, _, _ = self.request("POST", "/api/send", body=b"{}", headers={**AUTH, "Content-Type": "text/plain"})
        self.assertEqual(status, 415)
        self.assertEqual(len(self.fake.send_calls), 2)

    def test_send_multipart(self):
        self.start(allow_send=True)
        self.accept()

        def multipart(kind, data, **extra):
            fields = [{"name": "type", "value": kind}, {"name": "allowSend", "value": "true"}]
            fields += [{"name": name, "value": value} for name, value in extra.items()]
            return build_upload_multipart(fields, data, "x.png", "image/png")

        body, content_type = multipart("card", support.PNG_BYTES, cardText="hi")
        status, payload, _, _ = self.request("POST", "/api/send", body=body, headers={**AUTH, "Content-Type": content_type})
        self.assertEqual((status, payload["Kind"], self.fake.send_calls[-1][1]["type"]), (200, "card", 6))
        self.service._last_send_monotonic = 0.0
        body, content_type = multipart("image", support.JPEG_BYTES)
        status, payload, _, _ = self.request("POST", "/api/send", body=body, headers={**AUTH, "Content-Type": content_type})
        self.assertEqual((status, payload["Kind"], self.fake.uploads[-1][2], self.fake.send_calls[-1][1]["type"]), (200, "image", "image/jpeg", 4))
        self.assertEqual(self.fake.send_calls[-1][1]["appId"], 32475)

        no_file = (b'--B\r\nContent-Disposition: form-data; name="type"\r\n\r\nimage\r\n'
                   b'--B\r\nContent-Disposition: form-data; name="allowSend"\r\n\r\ntrue\r\n--B--\r\n')
        status, payload, _, _ = self.request("POST", "/api/send", body=no_file, headers={**AUTH, "Content-Type": "multipart/form-data; boundary=B"})
        self.assertEqual((status, payload["error"]["code"]), (400, "invalid_request"))
        status, payload, _, _ = self.request("POST", "/api/send", body=no_file[:-20], headers={**AUTH, "Content-Type": "multipart/form-data; boundary=B"})
        self.assertEqual((status, payload["error"]["code"]), (400, "invalid_request"))  # truncated
        body, content_type = multipart("emoji", support.PNG_BYTES)
        status, payload, _, _ = self.request("POST", "/api/send", body=body, headers={**AUTH, "Content-Type": content_type})
        self.assertEqual(status, 400)  # unknown multipart kind

        body, content_type = multipart("image", b"\x89PNG\r\n\x1a\n" + bytes(300 * 1024))
        try:
            status = self.request("POST", "/api/send", body=body, headers={**AUTH, "Content-Type": content_type})[0]
        except (ConnectionResetError, BrokenPipeError):
            status = 413  # the server is allowed to drop the connection after rejecting an oversized body
        self.assertEqual(status, 413)
        self.assertEqual(len(self.fake.send_calls), 2)

    def test_send_disabled_by_default(self):
        self.start()
        self.accept()
        status, payload, _, _ = self.request(
            "POST", "/api/send", body=b'{"type":"text","text":"hi","allowSend":true}', headers={**AUTH, **JSON_TYPE}
        )
        self.assertEqual((status, payload["error"]["code"]), (403, "not_allowed"))
        self.assertEqual(self.fake.send_calls, [])

    # -- transport ----------------------------------------------------------------
    def test_keep_alive_serves_several_requests_per_connection(self):
        self.start()
        connection = http.client.HTTPConnection(self.host, self.port, timeout=10)
        try:
            for _ in range(3):
                self.assertEqual(self.request("GET", "/api/status", headers=AUTH, conn=connection)[0], 200)
        finally:
            connection.close()


class ConfigTests(unittest.TestCase):
    def test_required_and_validated(self):
        with self.assertRaises(ConfigError):
            load_config({})
        with self.assertRaises(ConfigError):
            load_config({"ACCESS_KEY": "short"})
        base = {"ACCESS_KEY": "k" * 32}
        config = load_config({**base, "ALLOW_SEND": "YES", "PROBE_INTERVAL": "30", "MAX_IMAGE_MB": "1", "PORT": "8787"})
        self.assertEqual((config.allow_send, config.probe_interval, config.max_image_bytes, config.port), (True, 30, 1024 * 1024, 8787))
        self.assertEqual((config.host, config.port), ("0.0.0.0", 8787))
        self.assertIsNone(config.session_key)
        self.assertEqual(len(load_config({**base, "SESSION_KEY": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"}).session_key), 32)
        for bad in ({"PROBE_INTERVAL": "10"}, {"SESSION_KEY": "not*base64"}, {"SEEWO_PROXY": "ftp://x"},
                    {"LOG_LEVEL": "LOUD"}, {"ACCESS_KEY": "has a space in it, bad"}, {"PORT": "http"}):
            with self.assertRaises(ConfigError, msg=str(bad)):
                load_config({**base, **bad})


if __name__ == "__main__":
    unittest.main()
