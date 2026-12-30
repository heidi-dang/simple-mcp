"""submit_review: chief-only review of a reported workflow assignment, on a DB copy only."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

import test_mcp_protocol as base

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import server  # noqa: E402

LIVE_DB = Path("/home/asus/Workspace/ai-workflow-chat/workflow.sqlite")
APP_DIR = "/home/asus/Workspace/ai-workflow-chat"


def ctx_with(headers, scope=None):
    return types.SimpleNamespace(
        request_context=types.SimpleNamespace(
            request=types.SimpleNamespace(headers=headers, scope=scope or {})
        )
    )


DOT = ctx_with({"host": "127.0.0.1:8775", "content-type": "application/json"})
GROK = ctx_with({"host": "simple-mcp.tnaprovider.com.au", "cf-ray": "abc", "cf-connecting-ip": "1.2.3.4"})
MUSE = ctx_with(
    {"host": "simple-mcp.tnaprovider.com.au", "cf-ray": "abc", "cf-connecting-ip": "1.2.3.4"},
    scope={"api_key_name": "muse", "api_key_participant": "muse"},
)


def backup(src: Path, dst: Path) -> None:
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    d = sqlite3.connect(dst)
    s.backup(d)
    d.close()
    s.close()


def q(db: Path, sql: str, args=()):
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


class SubmitReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="submit-review-")
        self.db = Path(self.tmp.name) / "workflow-copy.sqlite"
        backup(LIVE_DB, self.db)
        # Normalize only the disposable copy: the live assignment may already
        # have been reviewed by Dot before this test suite runs.
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE work_assignments SET status='reported' WHERE id=2")
        conn.commit()
        conn.close()
        self._saved_db = server._WORKFLOW_DB
        server._WORKFLOW_DB = self.db
        server._PR_STATE.update(path=None, room=None, wf=None)
        self.assertEqual(q(self.db, "SELECT status FROM work_assignments WHERE id=2"), [("reported",)])

    def tearDown(self):
        room = server._PR_STATE.get("room")
        if room is not None:
            room.close()
        server._PR_STATE.update(path=None, room=None, wf=None)
        server._WORKFLOW_DB = self._saved_db
        self.tmp.cleanup()

    def counts(self):
        return (
            q(self.db, "SELECT count(*) FROM messages")[0][0],
            q(self.db, "SELECT status FROM work_assignments WHERE id=2")[0][0],
        )

    def assignee_token_on_copy(self):
        # The real assignee token is unknown (only its hash is stored); set a test token on the COPY.
        token = secrets.token_urlsafe(32)
        c = sqlite3.connect(self.db)
        c.execute("UPDATE participants SET token_hash=? WHERE id=2", (hashlib.sha256(token.encode()).hexdigest(),))
        c.commit()
        c.close()
        return token

    def app_flow(self):
        if APP_DIR not in sys.path:
            sys.path.insert(0, APP_DIR)
        from app import Room
        from collaboration import Participants
        from manual_workflow import Workflow
        room = Room(self.db)
        return room, Workflow(room, Participants(room))

    def test_grok_transport_is_rejected(self):
        before = self.counts()
        res = server.submit_review(2, "needs_changes", "please revise", ctx=GROK)
        self.assertFalse(res["ok"], res)
        self.assertIn("restricted to the chief", res["error"])
        self.assertEqual(self.counts(), before)

    def test_participant_identity_mapping_preserves_dot_and_grok(self):
        self.assertEqual(server._pr_transport_author(DOT), "Dot")
        self.assertEqual(server._pr_transport_author(GROK), "grok")
        self.assertEqual(server._pr_transport_author(MUSE), "muse")
        self.assertEqual(server._PR_AUTHORS["muse"], "AI · muse")

    def test_muse_mention_is_assignment_update_and_webhook_summary(self):
        self.assertEqual(server._wau_classify("Reply on assignment #2\n@muse handoff", 2), "mention")
        summary = server._pr_summary({"status": "accepted", "target": "@muse", "round": 1, "task_id": 2, "http_status": 200})
        self.assertEqual(summary["target"], "@muse")
        self.assertEqual(summary["http_status"], 200)

    def test_muse_create_assignment_after_dot_request(self):
        res = server.create_assignment("Cleanup assignment", "Clean fixture; verify deployment read-only", "muse-cleanup-create-test", 41, ctx=MUSE)
        self.assertNotIn("error", res, res)
        self.assertEqual(res["status"], "assigned")
        self.assertEqual(res["assignee"], "muse")
        self.assertEqual(q(self.db, "SELECT status FROM work_assignments WHERE id=?", (res["assignment_id"],)), [("assigned",)])
        dot = server.create_assignment("Nope", "Chief cannot create", "dot-create-test", 41, ctx=DOT)
        self.assertIn("error", dot, dot)

    def test_muse_handoff_submit_report_moves_to_reported(self):
        c = sqlite3.connect(self.db)
        c.execute("UPDATE work_assignments SET status='needs_changes' WHERE id=2")
        c.commit(); c.close()
        res = server.submit_report(2, "muse-task5-formal-report-test", "Task 5 formal report test", ctx=MUSE)
        self.assertNotIn("error", res, res)
        self.assertEqual(res["status"], "reported")
        self.assertEqual(res["reporter"], "AI · muse")
        self.assertEqual(q(self.db, "SELECT status FROM work_assignments WHERE id=2"), [("reported",)])
        msg = q(self.db, "SELECT author, text FROM messages WHERE id=?", (res["message_id"],))[0]
        self.assertEqual(msg[0], "AI · muse")
        self.assertTrue(msg[1].startswith("Report for assignment #2\n"))
        dot = server.submit_report(2, "dot-report-test", "Chief cannot report", ctx=DOT)
        self.assertIn("error", dot, dot)

    def test_muse_transport_is_rejected(self):
        before = self.counts()
        res = server.submit_review(2, "needs_changes", "please revise", ctx=MUSE)
        self.assertFalse(res["ok"], res)
        self.assertIn("restricted to the chief", res["error"])
        self.assertIn("identified as muse", res["error"])
        self.assertEqual(self.counts(), before)

    def test_unknown_transport_is_rejected(self):
        before = self.counts()
        res = server.submit_review(2, "reviewed", ctx=None)
        self.assertFalse(res["ok"], res)
        self.assertEqual(self.counts(), before)

    def test_dot_needs_changes_clears_lock_and_report_is_accepted(self):
        token = self.assignee_token_on_copy()
        room, flow = self.app_flow()
        try:
            with self.assertRaisesRegex(ValueError, "Wait for chief review"):
                flow.report(token, 2, "pip10-locked-check", "should be refused while reported")
        finally:
            room.close()

        res = server.submit_review(2, "needs_changes", "Task 1 reviewed; see notes.", ctx=DOT)
        self.assertEqual(res.get("status"), "needs_changes", res)
        self.assertEqual(res["decision"], "needs_changes")
        self.assertEqual(res["reviewer"], "AI · Dot")
        self.assertFalse(res["duplicate"])
        self.assertIsInstance(res["review_id"], int)
        self.assertEqual(res["task_id"], 2)
        msg = q(self.db, "SELECT author, text FROM messages WHERE id=?", (res["review_id"],))[0]
        self.assertEqual(msg[0], "AI · Dot")
        self.assertEqual(msg[1], "Review of assignment #2 · needs changes\nTask 1 reviewed; see notes.")
        shared = q(self.db, "SELECT participant_id FROM shared_messages WHERE message_id=?", (res["review_id"],))
        self.assertIn((2,), shared)

        room, flow = self.app_flow()
        try:
            receipt = flow.report(token, 2, "pip10-after-review", "report after chief review")
        finally:
            room.close()
        self.assertEqual(receipt["status"], "reported")
        self.assertEqual(q(self.db, "SELECT status FROM work_assignments WHERE id=2"), [("reported",)])

    def test_dot_reviewed_then_idempotent_retry(self):
        res = server.submit_review(2, "reviewed", ctx=DOT)
        self.assertEqual(res.get("status"), "reviewed", res)
        again = server.submit_review(2, "reviewed", "different note", ctx=DOT)
        self.assertTrue(again.get("duplicate"), again)
        self.assertEqual(again["review_id"], res["review_id"])
        before = self.counts()
        other = server.submit_review(2, "needs_changes", "x", ctx=DOT)
        self.assertFalse(other["ok"], other)
        self.assertIn("not 'reported'", other["error"])
        self.assertEqual(self.counts(), before)

    def test_bad_inputs(self):
        before = self.counts()
        for aid, dec, note in [
            (2, "approved", None),
            (2, "REVIEWED", None),
            (2, "", None),
            (0, "reviewed", None),
            (-1, "reviewed", None),
            (True, "reviewed", None),
            ("2", "reviewed", None),
            (999, "reviewed", None),
            (2, "reviewed", ""),
            (2, "reviewed", "bad\x00note"),
            (2, "reviewed", 5),
        ]:
            res = server.submit_review(aid, dec, note, ctx=DOT)
            self.assertIn("error", res, (aid, dec, note, res))
            self.assertFalse(res["ok"], (aid, dec, note, res))
        self.assertEqual(self.counts(), before)

    def test_not_reported_is_refused(self):
        c = sqlite3.connect(self.db)
        c.execute("UPDATE work_assignments SET status='assigned' WHERE id=2")
        c.commit()
        c.close()
        res = server.submit_review(2, "reviewed", ctx=DOT)
        self.assertFalse(res["ok"], res)
        self.assertIn("'assigned'", res["error"])


class SubmitReviewHttpTests(base.ProtocolAssertions, unittest.TestCase):
    """Over HTTP on an isolated server whose workflow DB is a copy."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="submit-review-http-")
        cls.db = Path(cls.tmp.name) / "workflow-copy.sqlite"
        backup(LIVE_DB, cls.db)
        conn = sqlite3.connect(cls.db)
        conn.execute("UPDATE work_assignments SET status='reported' WHERE id=2")
        conn.commit()
        conn.close()
        original_popen = base.subprocess.Popen

        def popen(command, *a, **kw):
            launcher = (
                f"import sys; sys.path.insert(0, {str(REPO)!r})\n"
                "from pathlib import Path\n"
                "import server\n"
                f"server._WORKFLOW_DB = Path({str(cls.db)!r})\n"
                "server.main()\n"
            )
            return original_popen([sys.executable, "-B", "-c", launcher], *a, **kw)

        base.subprocess.Popen = popen
        try:
            cls.srv = base.IsolatedServer(authenticated=True)
        finally:
            base.subprocess.Popen = original_popen

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()
        cls.tmp.cleanup()

    def call(self, args, headers=None):
        payload = base.envelope("tools/call", name="submit_review", arguments=args)
        status, _, body = self.post(payload, **({"headers": headers} if headers else {}))
        self.assertEqual(status, 200, body)
        return body["result"]["structuredContent"]

    def test_tool_count_is_33_and_listed(self):
        status, _, body = self.post(base.envelope("tools/list"))
        tools = body["result"]["tools"]
        self.assertEqual(len(tools), 36)
        tool = next(t for t in tools if t["name"] == "submit_review")
        self.assertEqual(tool["inputSchema"]["required"], ["assignment_id", "decision"])
        self.assertNotIn("ctx", tool["inputSchema"]["properties"])

    def test_http_grok_rejected_dot_local_accepted(self):
        res = self.call({"assignment_id": 2, "decision": "reviewed"}, headers={"cf-ray": "test-ray"})
        self.assertFalse(res["ok"], res)
        self.assertIn("restricted to the chief", res["error"])
        self.assertEqual(q(self.db, "SELECT status FROM work_assignments WHERE id=2"), [("reported",)])
        res = self.call({"assignment_id": 2, "decision": "bogus"})
        self.assertFalse(res["ok"], res)
        res = self.call({"assignment_id": 2, "decision": "needs_changes", "note": "HTTP smoke review"})
        self.assertEqual(res.get("status"), "needs_changes", res)
        self.assertEqual(res["reviewer"], "AI · Dot")


if __name__ == "__main__":
    unittest.main()

