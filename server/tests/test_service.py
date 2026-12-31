import json
import os
import time
import unittest

import support
from seewo_bridge.seewo import SeewoError
from seewo_bridge.service import (
    STATE_ERROR,
    STATE_NEEDS_RELOGIN,
    STATE_NO_SESSION,
    STATE_OK,
    BridgeService,
    InvalidInput,
    NoSession,
    NotAllowed,
    RateLimited,
)
from seewo_bridge.session import InvalidSession, SessionStore, now_ms
from seewo_bridge.vault import generate_key, read_bytes

AUTH_401 = SeewoError("auth", "HTTP 401: session rejected", http_status=401)
NETWORK = SeewoError("network", "network error: timeout")


def make_service(directory, **overrides):
    key = generate_key()
    store = SessionStore(directory, key)
    store.load()
    fake = support.FakeSeewo()
    kwargs = dict(allow_send=False, probe_interval=600, send_min_interval=2.0, max_image_bytes=1024 * 1024, cache_ttl=15.0)
    kwargs.update(overrides)
    service = BridgeService(store, fake, **kwargs)
    return service, fake, store, key


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = support.temp_dir()
        self.addCleanup(self.tmp.cleanup)
        self.service, self.fake, self.store, self.key = make_service(self.tmp.name)
        self.addCleanup(self.service.stop)

    def accept(self, **overrides):
        return self.service.accept_session(support.session_payload(**overrides))


class SessionLifecycleTests(Base):
    def test_no_session(self):
        status = self.service.status()
        self.assertEqual((status["state"], status["hasSession"], status["allowSend"]), (STATE_NO_SESSION, False, False))
        self.service.probe()
        self.assertEqual(self.service.status()["state"], STATE_NO_SESSION)
        with self.assertRaises(NoSession):
            self.service.read_notes()
        with self.assertRaises(NoSession):
            self.service.send("text", allow=True, text="hi")

    def test_accept_verifies_and_persists_sealed(self):
        payload = support.session_payload()
        changed, status = self.service.accept_session(payload)
        self.assertTrue(changed)
        self.assertEqual((status["state"], status["hasSession"], status["childUid"]), (STATE_OK, True, support.CHILD))
        action, params, cookie = self.fake.notes_calls[-1]
        self.assertEqual(params, {"start": 1, "pageSize": 20, "parentUid": support.PARENT, "childUid": support.CHILD})
        self.assertTrue(cookie.startswith("x-auth-token=" + payload["token"]))
        self.assertIn("connect.magick=abc123", cookie)
        blob = read_bytes(os.path.join(self.tmp.name, "session.seal"))
        self.assertIsNotNone(blob)
        self.assertNotIn(payload["token"].encode(), blob)  # never stored in clear text

    def test_same_session_is_a_heartbeat(self):
        self.accept()
        calls = len(self.fake.notes_calls)
        changed, status = self.accept()
        self.assertFalse(changed)
        self.assertEqual(status["state"], STATE_OK)
        self.assertEqual(len(self.fake.notes_calls), calls)
        changed, _ = self.accept(childUid="anotherchild00000000000000000000ff")
        self.assertTrue(changed)  # a different child is a new session

    def test_expired_cookies_are_not_sent(self):
        self.accept(cookies=[
            {"name": "connect.magick", "value": "abc123", "expiresAtMs": None},
            {"name": "acw_tc", "value": "stale", "expiresAtMs": now_ms() - 1},
        ])
        self.assertIn("connect.magick=abc123", self.fake.notes_calls[-1][2])
        self.assertNotIn("acw_tc", self.fake.notes_calls[-1][2])

    def test_invalid_payloads_are_rejected(self):
        for bad in ({"token": ""}, {"token": "a;b"}, {"parentUid": "has space"}, {"childUid": 5},
                   {"schema": 2}, {"cookies": "nope"}, {"cookies": [{"name": "a", "value": "x;inject"}]}, {"expiresAtMs": "soon"}):
            with self.assertRaises(InvalidSession, msg=str(bad)):
                self.service.accept_session(support.session_payload(**bad))
        with self.assertRaises(InvalidSession):
            self.service.accept_session("not an object")
        self.assertEqual(self.service.status()["state"], STATE_NO_SESSION)
        self.assertEqual(self.fake.calls, [])  # nothing was ever sent upstream

    def test_stored_x_auth_token_cookie_is_dropped(self):
        self.accept(cookies=[{"name": "x-auth-token", "value": "old-token", "expiresAtMs": None}])
        cookie = self.fake.notes_calls[-1][2]
        self.assertEqual(cookie.count("x-auth-token="), 1)

    def test_reload_with_same_key_and_rekey(self):
        payload = support.session_payload()
        self.service.accept_session(payload)
        restored = SessionStore(self.tmp.name, self.key)
        self.assertEqual(restored.load().to_dict()["token"], payload["token"])
        other = SessionStore(self.tmp.name, generate_key())
        self.assertIsNone(other.load())


class ProbeTests(Base):
    def test_auth_failure_means_relogin_and_recovers(self):
        self.accept()
        self.fake.notes_error = AUTH_401
        status = self.service.probe()
        self.assertEqual(status["state"], STATE_NEEDS_RELOGIN)
        self.assertEqual((status["lastError"]["kind"], status["lastError"]["http_status"]), ("auth", 401))
        self.assertGreater(status["nextProbeAt"], status["lastProbeAt"])
        self.fake.notes_error = None
        self.assertEqual(self.service.probe()["state"], STATE_OK)
        self.assertIsNone(self.service.status()["lastError"])

    def test_transient_failure_is_error_state(self):
        self.accept()
        self.fake.notes_error = NETWORK
        status = self.service.probe()
        self.assertEqual(status["state"], STATE_ERROR)
        self.assertEqual(status["consecutiveFailures"], 1)
        self.assertLessEqual(status["nextProbeAt"] - status["lastProbeAt"], 60_000)  # retried soon
        self.fake.notes_error = None
        self.assertEqual(self.service.probe()["state"], STATE_OK)

    def test_failed_read_updates_state_and_raises(self):
        self.accept()
        self.fake.notes_error = AUTH_401
        with self.assertRaises(SeewoError):
            self.service.read_notes()
        self.assertEqual(self.service.status()["state"], STATE_NEEDS_RELOGIN)

    def test_waf_fallback_refreshes_cookies_once(self):
        self.accept()
        self.fake.protocol_errors_left = 1
        result = self.service.read_notes(refresh=True)
        self.assertEqual(result["ReturnedCount"], 1)
        self.assertEqual(self.fake.renew_count, 1)
        self.assertIn("acw_tc=fresh", self.fake.notes_calls[-1][2])
        self.service.read_notes(refresh=True)  # still inside the WAF-cookie lifetime: no second renewal
        self.assertEqual(self.fake.renew_count, 1)
        self.assertIn("acw_tc=fresh", self.fake.notes_calls[-1][2])

    def test_waf_fallback_gives_up_when_cookies_do_not_help(self):
        self.accept()
        self.fake.protocol_errors_left = 5
        with self.assertRaises(SeewoError) as caught:
            self.service.read_notes(refresh=True)
        self.assertEqual(caught.exception.kind, "protocol")
        self.assertEqual(self.fake.renew_count, 1)
        self.assertEqual(self.service.status()["state"], STATE_ERROR)

    def test_child_name_is_inferred_and_cleared(self):
        self.fake.items = [
            support.sample_item(id="m1"),
            support.sample_item(id="m2", senderUid="child-uid", senderName="孩子丙"),
        ]
        _, status = self.accept()
        self.assertEqual(status["childName"], "孩子丙")
        self.assertEqual(self.service.probe()["childName"], "孩子丙")
        self.service.clear_session()
        self.assertIsNone(self.service.status()["childName"])

    def test_child_name_updates_from_read(self):
        self.accept()
        self.assertIsNone(self.service.status()["childName"])
        self.fake.items = [support.sample_item(senderUid="x", senderName="孩子丁")]
        self.service.read_notes(refresh=True)
        self.assertEqual(self.service.status()["childName"], "孩子丁")

    def test_probe_loop_runs_until_stopped(self):
        self.accept()
        self.service.stop()  # the cleanup helper is safe to call repeatedly
        self.service._last_probe_at = None
        self.service._stop.clear()
        self.service.start()
        deadline = time.monotonic() + 5
        while self.service.status()["lastProbeAt"] is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNotNone(self.service.status()["lastProbeAt"])
        self.service.stop()
        self.assertFalse(self.service._thread.is_alive())


class ReadTests(Base):
    def setUp(self):
        super().setUp()
        self.fake.items = [support.sample_item(id=f"m{i}", content=f"text {i}") for i in range(25)]
        self.accept()

    def test_pages_hide_content_by_default(self):
        first = self.service.read_notes()
        self.assertEqual((first["ReturnedCount"], first["Page"], first["PageSize"], first["Cached"]), (20, 1, 20, False))
        self.assertIn("id", first["MessageProperties"])
        self.assertNotIn("Content", first["Messages"][0])
        second = self.service.read_notes(page=2, with_content=True)
        self.assertEqual(second["ReturnedCount"], 5)
        self.assertEqual(second["Messages"][0]["Content"], "text 20")
        self.assertTrue(second["ContentShown"])

    def test_validation(self):
        for bad in ({"page": 0}, {"page": "x"}, {"page_size": 101}, {"page_size": 0}):
            with self.assertRaises(ValueError):
                self.service.read_notes(**bad)

    def test_cache_and_refresh(self):
        self.service.read_notes()
        calls = len(self.fake.notes_calls)
        cached = self.service.read_notes()
        self.assertTrue(cached["Cached"])
        self.assertEqual(len(self.fake.notes_calls), calls)
        forced = self.service.read_notes(refresh=True)
        self.assertFalse(forced["Cached"])
        self.assertEqual(len(self.fake.notes_calls), calls + 1)
        self.service.cache_ttl = -1.0
        self.assertFalse(self.service.read_notes()["Cached"])


class SendGuardTests(Base):
    def test_sending_switched_off(self):
        self.accept()
        with self.assertRaises(NotAllowed):
            self.service.send("text", allow=True, text="hi")
        self.assertEqual(self.fake.send_calls, [])

    def test_requires_explicit_allow_and_valid_input(self):
        self.service.allow_send = True
        self.accept()
        with self.assertRaises(NotAllowed):
            self.service.send("text", allow=False, text="hi")
        for kind, kwargs in (
            ("text", {"text": "  "}), ("text", {"text": "x" * 201}), ("text", {"text": "a\x00b"}), ("text", {"text": 5}),
            ("emoji", {"emojiId": "0"}), ("emoji", {"emojiId": "25"}), ("emoji", {"emojiId": 1}),
            ("image", {}), ("image", {"data": b"GIF89a" + bytes(30)}), ("image", {"data": b""}),
            ("card", {"data": support.PNG_BYTES, "cardText": ""}),
            ("announcement", {"text": "hi"}),
        ):
            with self.assertRaises(InvalidInput, msg=f"{kind} {kwargs}"):
                self.service.send(kind, allow=True, **kwargs)
        self.service.max_image_bytes = 16
        with self.assertRaises(InvalidInput):
            self.service.send("image", allow=True, data=support.PNG_BYTES)
        self.assertEqual(self.fake.send_calls, [])  # guards fire before anything is sent


class SendTests(Base):
    def setUp(self):
        super().setUp()
        self.service.allow_send = True
        self.service.send_min_interval = 0.0

    def test_text_and_emoji_use_inferred_context(self):
        self.accept()
        result = self.service.send("text", allow=True, text="你好")
        self.assertEqual((result["Success"], result["Kind"], result["Accepted"]), (True, "text", True))
        self.assertEqual(self.fake.send_calls[-1][1], {
            "senderUid": support.PARENT, "receiverUid": support.CHILD, "senderType": "parent",
            "schoolUid": support.SCHOOL, "classUid": support.CLASS, "type": 1, "content": "你好",
        })
        self.service.send("emoji", allow=True, emojiId="24")
        self.assertEqual(self.fake.send_calls[-1][1]["type"], 5)
        self.assertEqual(self.fake.send_calls[-1][1]["content"], "24")

    def test_explicit_context_override_wins(self):
        school, klass = "school000000000000000000000000000000ff", "class000000000000000000000000000000ff"
        self.accept(schoolUid=school, classUid=klass)
        self.service.send("text", allow=True, text="hi")
        params = self.fake.send_calls[-1][1]
        self.assertEqual((params["schoolUid"], params["classUid"]), (school, klass))

    def test_unknown_context_is_refused(self):
        self.fake.items = [support.sample_item(schoolUid=None, classUid=None)]
        self.accept(defaultSchoolUid="")
        with self.assertRaises(InvalidInput):
            self.service.send("text", allow=True, text="hi")
        self.assertEqual(self.fake.send_calls, [])

    def test_default_school_uid_fills_the_gap(self):
        # No message carries the school/class pair: an explicit class override plus the
        # parent's unitId (defaultSchoolUid) is the only way to know where to send.
        klass = "class000000000000000000000000000000ff"
        self.fake.items = [support.sample_item(schoolUid=None, classUid=None)]
        self.accept(classUid=klass)
        self.service.send("text", allow=True, text="hi")
        params = self.fake.send_calls[-1][1]
        self.assertEqual((params["schoolUid"], params["classUid"]), (support.SCHOOL, klass))


    def test_image_and_card(self):
        self.accept()
        self.service.send("image", allow=True, data=support.PNG_BYTES, filename="D:\\pics\\照片.png")
        self.assertEqual(self.fake.uploads[-1][:3], (support.PNG_BYTES, "D:\\pics\\照片.png", "image/png"))  # the real client sanitises the name later

        self.assertEqual(self.fake.send_calls[-1][1]["type"], 4)
        params = self.fake.send_calls[-1][1]
        self.assertEqual((params["resUrl"], params["resFileKey"], params["appId"]), ("https://files.example/private/x.png", "file-key-1", 32475))

        self.service.send("card", allow=True, data=support.JPEG_BYTES, filename="bg.jpg", cardText="贺卡正文")
        config = json.loads(self.fake.send_calls[-1][1]["resConfig"])
        self.assertEqual((config["bgUrl"], json.loads(config["content"])[0]["text"]), ("https://files.example/private/x.png", "贺卡正文"))
        self.assertEqual(self.fake.send_calls[-1][1]["type"], 6)
        self.assertEqual(self.fake.send_calls[-1][1]["tips"], "贺卡正文")

    def test_upload_and_send_failures_are_recorded(self):
        self.accept()
        self.fake.upload_error = SeewoError("http", "storage returned HTTP 400", http_status=400)
        with self.assertRaises(SeewoError):
            self.service.send("image", allow=True, data=support.PNG_BYTES)
        self.assertEqual(self.service.status()["state"], STATE_ERROR)  # not a dead session
        self.assertEqual(self.fake.send_calls, [])
        self.fake.upload_error = None
        self.fake.send_error = AUTH_401
        with self.assertRaises(SeewoError):
            self.service.send("text", allow=True, text="hi")
        self.assertEqual(self.service.status()["state"], STATE_NEEDS_RELOGIN)

    def test_rate_limit(self):
        self.service.send_min_interval = 2.0
        self.accept()
        self.service.send("text", allow=True, text="one")
        with self.assertRaises(RateLimited):
            self.service.send("text", allow=True, text="two")
        self.service._last_send_monotonic = 0.0
        self.service.send("text", allow=True, text="three")
        self.assertEqual(len(self.fake.send_calls), 2)

    def test_send_invalidates_message_cache(self):
        self.accept()
        self.service.read_notes()
        self.assertTrue(self.service.read_notes()["Cached"])
        self.service.send("text", allow=True, text="new")
        self.assertFalse(self.service.read_notes()["Cached"])


class ClearTests(Base):
    def test_clear(self):
        self.accept()
        status = self.service.clear_session()
        self.assertEqual((status["state"], status["hasSession"]), (STATE_NO_SESSION, False))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "session.seal")))
        self.service.clear_session()  # idempotent


if __name__ == "__main__":
    unittest.main()
