"""Long waits: wait_for_mention cap/transport limits and wait_for_assignment_update, on DB copies only."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

import test_mcp_protocol as base
import workflow_fixture  # noqa: E402  (installs the isolated fixture for test_submit_review too)
from test_submit_review import DOT, GROK, LIVE_DB, q

backup = workflow_fixture.fixture_backup

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import server  # noqa: E402


class _CopyDbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="long-wait-")
        self.db = Path(self.tmp.name) / "workflow-copy.sqlite"
        backup(LIVE_DB, self.db)
        self._saved = server._WORKFLOW_DB
        server._WORKFLOW_DB = self.db
        self.max_id = q(self.db, "SELECT COALESCE(MAX(id),0) FROM messages")[0][0]

    def tearDown(self):
        server._WORKFLOW_DB = self._saved
        self.tmp.cleanup()

    def write(self, sql, args=()):
        c = sqlite3.connect(self.db)
        cur = c.execute(sql, args)
        c.commit()
        i = cur.lastrowid
        c.close()
        return i

    def later(self, delay, fn):
        t = threading.Timer(delay, fn)
        t.start()
        self.addCleanup(t.cancel)
        return t

    def add_message(self, author, text):
        return self.write(
            "INSERT INTO messages(author,kind,text,created) VALUES(?,?,?,?)", (author, "message", text, int(time.time()))
        )


class BudgetTests(unittest.TestCase):
    def test_cap_is_600_and_default_20(self):
        self.assertEqual(server._WFM_MAX_TIMEOUT, 600)
        self.assertEqual(server._WFM_DEFAULT_TIMEOUT, 20)
        self.assertEqual(server._wfm_budget(10000, DOT), (600, 600, False))
        self.assertEqual(server._wfm_budget(600, None), (600, 600, False))
        self.assertEqual(server._wfm_budget(120, DOT), (120, 120, False))
        self.assertEqual(server._wfm_budget(20, DOT), (20, 20, False))
        self.assertEqual(server._wfm_budget(-5, DOT), (0, 0, False))
        self.assertEqual(server._wfm_budget("bad", DOT), (20, 20, False))

    def test_cloudflare_is_limited_to_85(self):
        self.assertEqual(server._WFM_CLOUDFLARE_MAX_TIMEOUT, 85)
        self.assertEqual(server._wfm_budget(600, GROK), (600, 85, True))
        self.assertEqual(server._wfm_budget(86, GROK), (86, 85, True))
        self.assertEqual(server._wfm_budget(85, GROK), (85, 85, False))
        self.assertEqual(server._wfm_budget(20, GROK), (20, 20, False))


class MentionWaitTests(_CopyDbCase):
    def test_timeout_returns_timed_out_and_next_since_id(self):
        res = server.wait_for_mention(self.max_id, 1, ctx=DOT)
        self.assertTrue(res["timed_out"], res)
        self.assertEqual(res["items"], [])
        self.assertEqual(res["next_since_id"], self.max_id)
        self.assertNotIn("transport_limited", res)

    def test_wake_on_new_mention(self):
        self.later(1.0, lambda: self.add_message("AI · Dot", "Reply on assignment #2\n@grok ping"))
        t0 = time.monotonic()
        res = server.wait_for_mention(self.max_id, 30, ctx=DOT)
        self.assertFalse(res["timed_out"], res)
        self.assertEqual(len(res["items"]), 1)
        self.assertLess(time.monotonic() - t0, 10)

    def test_cloudflare_timeout_returns_early_with_hint(self):
        saved = server._WFM_CLOUDFLARE_MAX_TIMEOUT
        server._WFM_CLOUDFLARE_MAX_TIMEOUT = 2
        try:
            t0 = time.monotonic()
            res = server.wait_for_mention(self.max_id, 600, ctx=GROK)
            elapsed = time.monotonic() - t0
        finally:
            server._WFM_CLOUDFLARE_MAX_TIMEOUT = saved
        self.assertTrue(res["timed_out"], res)
        self.assertTrue(res["transport_limited"], res)
        self.assertEqual(res["effective_timeout_sec"], 2)
        self.assertEqual(res["requested_timeout_sec"], 600)
        self.assertEqual(res["next_since_id"], self.max_id)
        self.assertIn("call again", res["hint"])
        self.assertLess(elapsed, 6)

    def test_local_long_wait_is_not_limited(self):
        saved = server._WFM_CLOUDFLARE_MAX_TIMEOUT
        server._WFM_CLOUDFLARE_MAX_TIMEOUT = 1
        try:
            t0 = time.monotonic()
            res = server.wait_for_mention(self.max_id, 3, ctx=DOT)
            elapsed = time.monotonic() - t0
        finally:
            server._WFM_CLOUDFLARE_MAX_TIMEOUT = saved
        self.assertTrue(res["timed_out"])
        self.assertNotIn("transport_limited", res)
        self.assertGreaterEqual(elapsed, 2.8)


class AssignmentWaitTests(_CopyDbCase):
    def test_timeout_path(self):
        res = server.wait_for_assignment_update(2, self.max_id, 1, ctx=DOT)
        self.assertTrue(res["timed_out"], res)
        self.assertEqual(res["next_since_id"], self.max_id)
        self.assertEqual(res["events"], [])
        self.assertFalse(res["status_changed"])
        self.assertEqual(res["status"], "reported")

    def test_omitted_since_id_starts_at_latest(self):
        res = server.wait_for_assignment_update(2, None, 0, ctx=DOT)
        self.assertTrue(res["timed_out"], res)
        self.assertEqual(res["next_since_id"], self.max_id)

    def test_wake_on_mention(self):
        self.later(1.0, lambda: self.add_message("AI · Dot", "Reply on assignment #2\n@grok next task"))
        res = server.wait_for_assignment_update(2, self.max_id, 30, ctx=DOT)
        self.assertFalse(res["timed_out"], res)
        self.assertEqual([e["kind"] for e in res["events"]], ["mention"])
        self.assertEqual(res["next_since_id"], self.max_id + 1)

    def test_mention_for_other_assignment_is_ignored(self):
        self.add_message("AI · Dot", "Reply on assignment #1\n@grok other")
        res = server.wait_for_assignment_update(2, self.max_id, 0, ctx=DOT)
        self.assertTrue(res["timed_out"], res)
        self.assertEqual(res["next_since_id"], self.max_id + 1)

    def test_wake_on_report(self):
        def add_report():
            self.write("INSERT INTO work_reports(assignment_id,request_id,text,created) VALUES(2,?,?,?)",
                       ("long-wait-report", "report body", int(time.time())))
            self.add_message("AI · grok", "Report for assignment #2\nreport body")
        self.later(1.0, add_report)
        res = server.wait_for_assignment_update(2, self.max_id, 30, ctx=DOT)
        self.assertFalse(res["timed_out"], res)
        self.assertEqual([e["kind"] for e in res["events"]], ["report"])

    def test_wake_on_review_and_status_change(self):
        def review():
            self.add_message("AI · Dot", "Review of assignment #2 · needs changes\nplease fix")
            self.write("UPDATE work_assignments SET status='needs_changes' WHERE id=2")
        self.later(1.0, review)
        res = server.wait_for_assignment_update(2, self.max_id, 30, ctx=DOT)
        self.assertFalse(res["timed_out"], res)
        self.assertEqual([e["kind"] for e in res["events"]], ["review"])
        self.assertEqual(res["events"][0]["decision"], "needs_changes")
        self.assertTrue(res["status_changed"])
        self.assertEqual(res["previous_status"], "reported")
        self.assertEqual(res["status"], "needs_changes")

    def test_wake_on_status_change_without_message(self):
        self.later(1.0, lambda: self.write("UPDATE work_assignments SET status='needs_changes' WHERE id=2"))
        res = server.wait_for_assignment_update(2, None, 30, ctx=DOT)
        self.assertFalse(res["timed_out"], res)
        self.assertTrue(res["status_changed"])
        self.assertEqual(res["events"], [])

    def test_cloudflare_limit(self):
        saved = server._WFM_CLOUDFLARE_MAX_TIMEOUT
        server._WFM_CLOUDFLARE_MAX_TIMEOUT = 2
        try:
            res = server.wait_for_assignment_update(2, self.max_id, 600, ctx=GROK)
        finally:
            server._WFM_CLOUDFLARE_MAX_TIMEOUT = saved
        self.assertTrue(res["timed_out"], res)
        self.assertTrue(res["transport_limited"], res)
        self.assertEqual(res["next_since_id"], self.max_id)

    def test_bad_inputs(self):
        for aid, since in [(0, None), (True, None), (999, None), (2, -1), (2, True)]:
            res = server.wait_for_assignment_update(aid, since, 0, ctx=DOT)
            self.assertFalse(res["ok"], (aid, since, res))

    def test_read_only(self):
        before = q(self.db, "SELECT count(*) FROM messages")[0][0]
        server.wait_for_assignment_update(2, self.max_id, 0, ctx=DOT)
        self.assertEqual(q(self.db, "SELECT count(*) FROM messages")[0][0], before)


class LongWaitHttpTests(base.ProtocolAssertions, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="long-wait-http-")
        cls.db = Path(cls.tmp.name) / "workflow-copy.sqlite"
        backup(LIVE_DB, cls.db)
        original_popen = base.subprocess.Popen

        def popen(command, *a, **kw):
            launcher = (
                f"import sys; sys.path.insert(0, {str(REPO)!r})\n"
                "from pathlib import Path\n"
                "import server\n"
                f"server._WORKFLOW_DB = Path({str(cls.db)!r})\n"
                "server._WFM_CLOUDFLARE_MAX_TIMEOUT = 2\n"
                "server.main()\n"
            )
            return original_popen([sys.executable, "-B", "-c", launcher], *a, **kw)

        base.subprocess.Popen = popen
        try:
            cls.srv = base.IsolatedServer(authenticated=True)
        finally:
            base.subprocess.Popen = original_popen
        cls.max_id = q(cls.db, "SELECT COALESCE(MAX(id),0) FROM messages")[0][0]

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()
        cls.tmp.cleanup()

    def call(self, name, args, headers=None):
        payload = base.envelope("tools/call", name=name, arguments=args)
        status, _, body = self.post(payload, **({"headers": headers} if headers else {}))
        self.assertEqual(status, 200, body)
        return body["result"]["structuredContent"]

    def test_tool_count_is_34(self):
        status, _, body = self.post(base.envelope("tools/list"))
        tools = body["result"]["tools"]
        self.assertEqual(len(tools), 34)
        names = {t["name"] for t in tools}
        self.assertIn("wait_for_assignment_update", names)
        tool = next(t for t in tools if t["name"] == "wait_for_assignment_update")
        self.assertEqual(tool["inputSchema"]["required"], ["assignment_id"])
        self.assertNotIn("ctx", tool["inputSchema"]["properties"])
        for n in ("wait_for_mention", "wait_for_assignment_update"):
            desc = next(t for t in tools if t["name"] == n)["description"]
            self.assertIn("85 seconds", desc)
            self.assertIn("600", desc)

    def test_http_cloudflare_header_limits_wait(self):
        t0 = time.monotonic()
        res = self.call("wait_for_mention", {"since_id": self.max_id, "timeout_sec": 600}, headers={"cf-connecting-ip": "1.2.3.4"})
        self.assertTrue(res["timed_out"], res)
        self.assertTrue(res.get("transport_limited"), res)
        self.assertLess(time.monotonic() - t0, 8)
        res = self.call("wait_for_assignment_update", {"assignment_id": 2, "timeout_sec": 600}, headers={"cf-ray": "x"})
        self.assertTrue(res.get("transport_limited"), res)
        res = self.call("wait_for_assignment_update", {"assignment_id": 2, "since_id": self.max_id, "timeout_sec": 0})
        self.assertTrue(res["timed_out"], res)
        self.assertNotIn("transport_limited", res)


if __name__ == "__main__":
    unittest.main()

