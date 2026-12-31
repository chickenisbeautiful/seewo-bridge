import http.server
import json
import socket
import threading
import unittest

import support
from seewo_bridge import notes, seewo
from seewo_bridge.seewo import (
    ACTION_NOTES,
    SeewoClient,
    SeewoError,
    decode_sc_data,
    detect_image,
    json_bytes,
    parse_set_cookie,
    snippet,
    upload_filename,
)


class FakeServer:
    """Scriptable local HTTP stub for the Seewo API."""

    def __init__(self):
        fake = self
        self.requests = []
        self.headers_seen = []
        self.routes = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _serve(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                status, payload, extra = fake.handle(self.path, self.command, body, self.headers)
                data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", extra.pop("Content-Type", "application/json; charset=utf-8"))
                self.send_header("Content-Length", str(len(data)))
                for name, value in extra.items():
                    for item in (value if isinstance(value, list) else [value]):
                        self.send_header(name, item)
                self.end_headers()
                self.wfile.write(data)

            do_GET = _serve
            do_POST = _serve

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"

    def route(self, path, function):
        self.routes[path] = function

    def handle(self, path, method, body, headers):
        self.requests.append((path, method, body, headers.get("Cookie")))
        self.headers_seen.append(headers)
        route = self.routes.get(path.split("?", 1)[0])
        if route:
            return route(method, body, headers)
        return 404, {"message": "no route"}, {}

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def notes_route(method, body, headers):
    return 200, support.wire_notes_payload([support.sample_item(content="你好")]), {}


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.stub = FakeServer()
        self.client = SeewoClient(self.stub.base, timeout=5)

    def tearDown(self):
        self.stub.stop()

    def test_call_sends_compact_json_and_decodes_sc_data(self):
        self.stub.route("/class/apis.json", notes_route)
        params = {"start": 1, "pageSize": 20, "parentUid": support.PARENT, "childUid": support.CHILD}
        payload = self.client.call(ACTION_NOTES, params, "x-auth-token=tok")
        path, method, body, cookie = self.stub.requests[-1]
        self.assertEqual(path, "/class/apis.json?action=" + ACTION_NOTES)
        self.assertEqual(method, "POST")
        self.assertEqual(json.loads(body), {"action": ACTION_NOTES, "params": params})
        self.assertIn(b'"action":"', body)  # compact, like ConvertTo-Json -Compress
        self.assertEqual(cookie, "x-auth-token=tok")
        self.assertEqual(payload["data"]["result"][0]["content"], "你好")

    def test_401_and_403_are_auth_errors(self):
        for status in (401, 403):
            self.stub.route("/class/apis.json", lambda m, b, h, s=status: (s, {"message": "no"}, {}))
            with self.assertRaises(SeewoError) as caught:
                self.client.call(ACTION_NOTES, {}, "")
            self.assertEqual(caught.exception.kind, "auth")
            self.assertEqual(caught.exception.http_status, status)

    def test_html_page_is_a_protocol_error(self):
        self.stub.route("/class/apis.json", lambda m, b, h: (200, b"<html>WAF challenge</html>", {}))
        with self.assertRaises(SeewoError) as caught:
            self.client.call(ACTION_NOTES, {}, "")
        self.assertEqual(caught.exception.kind, "protocol")

    def test_api_failure_codes(self):
        self.stub.route("/class/apis.json", lambda m, b, h: (200, {"code": "A0310", "message": "denied", "statusCode": 200}, {}))
        with self.assertRaises(SeewoError) as caught:
            self.client.call(ACTION_NOTES, {}, "")
        self.assertEqual((caught.exception.kind, caught.exception.api_code), ("api", "A0310"))
        self.stub.route("/class/apis.json", lambda m, b, h: (200, {"statusCode": 500, "message": "boom"}, {}))
        with self.assertRaises(SeewoError) as caught:
            self.client.call(ACTION_NOTES, {}, "")
        self.assertEqual((caught.exception.kind, caught.exception.api_status), ("api", 500))
        self.stub.route("/class/apis.json", lambda m, b, h: (200, {"code": "000000", "statusCode": 200, "data": None}, {}))
        self.assertEqual(self.client.call(ACTION_NOTES, {}, ""), {"code": "000000", "statusCode": 200, "data": None})

    def test_other_statuses_and_redirects_are_http_errors(self):
        for status in (500, 302):
            self.stub.route("/class/apis.json", lambda m, b, h, s=status: (s, {"message": "x"}, {"Location": self.stub.base + "/elsewhere"}))
            with self.assertRaises(SeewoError) as caught:
                self.client.call(ACTION_NOTES, {}, "")
            self.assertEqual((caught.exception.kind, caught.exception.http_status), ("http", status))
        self.assertEqual(len(self.stub.requests), 2)  # the redirect was not followed

    def test_connection_refused_is_a_network_error(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        with self.assertRaises(SeewoError) as caught:
            SeewoClient(f"http://127.0.0.1:{port}", timeout=5).call(ACTION_NOTES, {}, "")
        self.assertEqual(caught.exception.kind, "network")

    def test_renew_cookie(self):
        self.stub.route("/class/x-cookie", lambda m, b, h: (
            200, {"message": "cookie was setted!", "statusCode": 200},
            {"Set-Cookie": ["acw_tc=abc123;path=/;HttpOnly;Max-Age=1800", "x-auth-token=\"tok-1\"; Max-Age=604800; Path=/; HttpOnly"]},
        ))
        self.assertEqual(self.client.renew_cookie("tok-1"), [("acw_tc", "abc123"), ("x-auth-token", "tok-1")])
        self.assertEqual(json.loads(self.stub.requests[-1][2]), {"accessToken": "tok-1", "maxAge": seewo.COOKIE_MAX_AGE_MS})
        self.stub.route("/class/x-cookie", lambda m, b, h: (401, {"message": "bad token"}, {}))
        with self.assertRaises(SeewoError) as caught:
            self.client.renew_cookie("tok-1")
        self.assertEqual(caught.exception.kind, "auth")

    def test_get_client_ip(self):
        self.stub.route("/class/getIp", lambda m, b, h: (200, {"data": "203.0.113.7"}, {}))
        self.assertEqual(self.client.get_client_ip(), "203.0.113.7")
        self.assertEqual(self.stub.requests[-1][1], "GET")
        self.stub.route("/class/getIp", lambda m, b, h: (200, b"not json", {}))
        with self.assertRaises(SeewoError):
            self.client.get_client_ip()

    def test_upload_image_full_flow(self):
        self.stub.route("/class/getIp", lambda m, b, h: (200, {"data": "203.0.113.7"}, {}))
        self.stub.route("/class/apis.json", lambda m, b, h: (200, {"statusCode": 200, "data": {
            "policyResult": {"uploadUrl": f"https://files.example/u", "formFields": [{"name": "OSSAccessKeyId", "value": "LTAn"}, {"key": "policy", "value": "eyJ"}]}}}, {}))
        received = {}

        def upload(method, body, headers):
            received.update(method=method, body=body, ctype=headers.get("Content-Type"), cookie=headers.get("Cookie"))
            return 200, {"data": {"downloadUrl": "https://files.example/d/x.png", "fileKey": "fk-1"}}, {}

        self.stub.route("/u", upload)
        real_send = self.client._send
        self.client._send = lambda url, data, headers, method="POST": (
            real_send(f"http://127.0.0.1:{self.stub.port}/u", data, headers) if url == "https://files.example/u" else real_send(url, data, headers, method)
        )
        result = self.client.upload_image(support.PNG_BYTES, "photo.png", "image/png", support.PARENT, "x-auth-token=tok")
        self.assertEqual(result, {"downloadUrl": "https://files.example/d/x.png", "fileKey": "fk-1", "appId": seewo.UPLOAD_APP_ID})
        self.assertEqual(received["method"], "POST")
        self.assertIsNone(received["cookie"])  # the storage upload is unauthenticated
        self.assertTrue(received["ctype"].startswith("multipart/form-data; boundary=----SeewoBridge"))
        self.assertIn(b'name="file"; filename="photo.png"', received["body"])
        self.assertIn(support.PNG_BYTES, received["body"])
        policy = json.loads(self.stub.requests[1][2])
        self.assertEqual(policy["action"], seewo.ACTION_UPLOAD_POLICY)
        self.assertEqual(policy["params"]["clientIp"], "203.0.113.7")
        self.assertEqual(policy["params"]["clientId"], support.PARENT)
        self.assertFalse(policy["params"]["isQuickPolicy"])

    def test_upload_rejects_non_https_policy_url(self):
        self.stub.route("/class/getIp", lambda m, b, h: (200, {"data": "203.0.113.7"}, {}))
        self.stub.route("/class/apis.json", lambda m, b, h: (200, {"statusCode": 200, "data": {"policyResult": {"uploadUrl": "http://files.example/u", "formFields": []}}}, {}))
        with self.assertRaises(SeewoError) as caught:
            self.client.upload_image(support.PNG_BYTES, "photo.png", "image/png", support.PARENT, "x")
        self.assertEqual(caught.exception.kind, "protocol")


class HelperTests(unittest.TestCase):
    def test_detect_image_by_magic_bytes(self):
        self.assertEqual(detect_image(support.PNG_BYTES), ("image/png", ".png"))
        self.assertEqual(detect_image(support.JPEG_BYTES), ("image/jpeg", ".jpg"))
        with self.assertRaises(ValueError):
            detect_image(b"GIF89a" + bytes(20))

    def test_upload_filename(self):
        self.assertEqual(upload_filename("photo.png", ".png"), "photo.png")
        self.assertEqual(upload_filename('C:\\pics\\我的 "photo".jpeg', ".jpg"), "__ _photo_.jpg")
        self.assertEqual(upload_filename(".png", ".png"), "image.png")
        self.assertEqual(upload_filename("photo.dat", ".jpg"), "photo.dat.jpg")

    def test_parse_set_cookie(self):
        self.assertEqual(parse_set_cookie("x-auth-token=abc; Max-Age=604800; Path=/; HttpOnly"), ("x-auth-token", "abc"))
        self.assertEqual(parse_set_cookie('t="quoted value"; Path=/'), ("t", "quoted value"))
        with self.assertRaises(SeewoError):
            parse_set_cookie("no-equals-here")

    def test_json_bytes_is_compact_utf8(self):
        self.assertEqual(json_bytes({"a": 1, "b": "中文"}), '{"a":1,"b":"中文"}'.encode("utf-8"))

    def test_snippet_is_printable(self):
        self.assertEqual(snippet(b"<html>\r\n<script>\x00x</script>"), "<html>  <script> x</script>")
        self.assertEqual(snippet(b""), "")

    def test_decode_sc_data(self):
        self.assertEqual(decode_sc_data({"data": support.sc_data({"x": 1})}), {"data": {"x": 1}})
        self.assertEqual(decode_sc_data({"data": {"plain": 1}}), {"data": {"plain": 1}})
        with self.assertRaises(SeewoError):
            decode_sc_data({"data": "scData:not*base64*"})
        with self.assertRaises(SeewoError):
            decode_sc_data({"data": "scData:" + "AAAA"})


class NotesTests(unittest.TestCase):
    def test_summarize_hides_content_by_default(self):
        row = notes.summarize_message(support.sample_item(content="secret text"), support.PARENT, False)
        self.assertEqual(row["ContentLength"], 11)
        self.assertNotIn("Content", row)
        self.assertTrue(row["IsOwn"])
        row = notes.summarize_message(support.sample_item(content="secret text"), support.PARENT, True)
        self.assertEqual(row["Content"], "secret text")
        self.assertFalse(notes.summarize_message(support.sample_item(), "someone-else", False)["IsOwn"])

    def test_summarize_card_and_resource(self):
        config = notes.card_config("https://f/bg.png", "卡片正文")
        row = notes.summarize_message(support.sample_item(type=6, content="", resUrl="https://f/r.png", resConfig=config), support.PARENT, True)
        self.assertTrue(row["HasResource"] and row["HasCardConfig"])
        self.assertEqual((row["CardText"], row["ResourceUrl"]), ("卡片正文", "https://f/r.png"))
        self.assertIsNone(notes.summarize_message(support.sample_item(type=6, resConfig="{not json"), support.PARENT, True)["CardText"])

    def test_card_config_shape(self):
        config = json.loads(notes.card_config("https://f/bg.png", "hi"))
        self.assertEqual((config["bgUrl"], config["width"], config["height"], config["templateId"]), ("https://f/bg.png", 960, 540, ""))
        block = json.loads(config["content"])[0]
        self.assertEqual((block["type"], block["text"], block["fontColor"], block["fontSize"]), (2, "hi", "#19191a", 28))

    def test_infer_child_name(self):
        decoded = decode_sc_data(support.wire_notes_payload([
            support.sample_item(senderName="", receiverName="孩子甲"),
            support.sample_item(senderUid="someone-else", senderName="孩子乙"),
        ]))
        self.assertEqual(notes.infer_child_name(decoded, support.PARENT), "孩子乙")  # the child's own senderName wins
        own_only = decode_sc_data(support.wire_notes_payload([support.sample_item(senderName="", receiverName="孩子甲")]))
        self.assertEqual(notes.infer_child_name(own_only, support.PARENT), "孩子甲")  # fallback to receiverName
        self.assertEqual(notes.infer_child_name(support.notes_payload([]), support.PARENT), "")
        self.assertEqual(notes.infer_child_name(support.notes_payload([support.sample_item()]), support.PARENT), "")

    def test_infer_context_and_pagination(self):
        decoded = decode_sc_data(support.wire_notes_payload([support.sample_item(schoolUid=None), support.sample_item()]))
        self.assertEqual(notes.infer_context(decoded), (support.SCHOOL, support.CLASS))
        self.assertEqual(notes.infer_context(support.wire_notes_payload([])), ("", ""))
        self.assertEqual(notes.summarize_page(decoded, support.PARENT, page=1, page_size=20, with_content=False, cached=False, fetched_at=1)["ReturnedCount"], 2)
        self.assertEqual(notes.clamp_pagination(None, None), (20, 1))
        self.assertEqual(notes.clamp_pagination("5", "3"), (5, 3))
        for bad in ((101, 1), (20, 0), ("x", 1), (20, -1)):
            with self.assertRaises(ValueError):
                notes.clamp_pagination(*bad)


if __name__ == "__main__":
    unittest.main()
