import hashlib, hmac, io, os, sys, tempfile, time, unittest
from contextlib import redirect_stderr
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from slack_receiver import Queue, handle, verify, log_status, pending_status

SECRET = "test-signing-secret"
def sign(ts, body):
    return "v0=" + hmac.new(SECRET.encode(), b"v0:%d:" % ts + body, hashlib.sha256).hexdigest()

class SlackReceiverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.q = Queue(os.path.join(self.tmp.name, "q.sqlite"))
    def tearDown(self):
        self.tmp.cleanup()
    def test_signature_valid_invalid_stale(self):
        ts, body = int(time.time()), b'{"type":"event_callback"}'
        self.assertTrue(verify(SECRET, str(ts), body, sign(ts, body)))
        self.assertFalse(verify(SECRET, str(ts), body, "v0=" + "0" * 64))
        self.assertFalse(verify(SECRET, str(ts - 600), body, sign(ts - 600, body)))
        self.assertFalse(verify("", str(ts), body, sign(ts, body)))
    def test_challenge(self):
        status, body = handle({"type": "url_verification", "challenge": "abc"}, self.q)
        self.assertEqual((status, body), (200, {"challenge": "abc"}))
    def test_mention_queued_once_duplicate_dropped(self):
        payload = {"type": "event_callback", "event_id": "Ev1", "team_id": "T1",
                   "event": {"type": "app_mention", "channel": "C1", "user": "U1",
                             "ts": "1.2", "text": "<@U9> hello"}}
        self.assertEqual(handle(payload, self.q)[1], {"ok": True, "queued": True, "duplicate": False})
        self.assertEqual(handle(payload, self.q)[1], {"ok": True, "queued": False, "duplicate": True})
        events = self.q.pending()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["channel"], "C1")
        self.assertTrue(self.q.ack("Ev1"))
        self.assertEqual(self.q.pending(), [])
    def test_non_mention_and_bot_ignored(self):
        for event in ({"type": "message", "text": "hello"},
                      {"type": "app_mention", "text": "x", "bot_id": "B1"}):
            status, body = handle({"type": "event_callback", "event_id": "Ev2", "event": event}, self.q)
            self.assertEqual(body, {"ok": True, "ignored": True})
        self.assertEqual(self.q.pending(), [])
    def test_pending_status_count_only(self):
        self.assertEqual(pending_status(self.q), {"pending": 0})
        payload = {"type": "event_callback", "event_id": "EvStatus",
                   "event": {"type": "app_mention", "channel": "C1", "user": "U1",
                             "ts": "1", "text": "<@U9> hello"}}
        handle(payload, self.q)
        body = pending_status(self.q)
        self.assertEqual(body, {"pending": 1})
        self.assertEqual(set(body), {"pending"})
        self.q.ack("EvStatus")
        self.assertEqual(pending_status(self.q), {"pending": 0})
    def test_message_mention_queued(self):
        payload = {"type": "event_callback", "event_id": "Ev3",
                   "event": {"type": "message", "channel": "C1", "user": "U1", "ts": "1", "text": "@muse hi"}}
        self.assertTrue(handle(payload, self.q)[1]["queued"])

if __name__ == "__main__":
    unittest.main()

class LogStatusTest(unittest.TestCase):
    def test_log_has_status_no_body_or_secret(self):
        buf = io.StringIO()
        with redirect_stderr(buf):
            log_status("POST", "/webhooks/slack", 401, "url_verification", True)
        out = buf.getvalue()
        self.assertIn("status=401", out)
        self.assertIn("type=url_verification", out)
        self.assertNotIn("challenge", out)
