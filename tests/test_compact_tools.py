"""Compact tool surface wire tests."""
from __future__ import annotations
import json, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_mcp_protocol import IsolatedServer, envelope

EXPECTED = {"system_info","read_file","find_files","search_files","detect_project","run_command","run_tests","opencode_task","ask_user","file_ops","git_ops","task_ops","terminal_ops"}

class CompactToolsTests(unittest.TestCase):
    def call(self, srv, name, arguments):
        payload = envelope("tools/call", name=name, arguments=arguments)
        status, headers, body = srv.request(payload, auth={"Authorization":f"Bearer {srv.key}"}, headers={"Mcp-Method":"tools/call","Mcp-Name":name})
        self.assertEqual(status, 200, body)
        result = body["result"]
        return json.loads(result["content"][0]["text"])

    def test_compact_surface_and_dispatch(self):
        srv = IsolatedServer(True)
        try:
            status, headers, body = srv.request(envelope("tools/list"), auth={"Authorization":f"Bearer {srv.key}"}, headers={"Mcp-Method":"tools/list"})
            self.assertEqual(status, 200, body)
            tools = body["result"]["tools"]
            self.assertEqual({t["name"] for t in tools}, EXPECTED)
            self.assertEqual(len(tools), 13)
            listed = self.call(srv, "file_ops", {"action":"list","arguments":{"path":str(srv.home)}})
            self.assertTrue(listed["ok"], listed)
            bad = self.call(srv, "git_ops", {"action":"nope","arguments":{}})
            self.assertFalse(bad["ok"]); self.assertIn("unknown action", bad["error"])
            missing = self.call(srv, "file_ops", {"action":"write","arguments":{"path":"x"}})
            self.assertFalse(missing["ok"]); self.assertIn("missing arguments", missing["error"])
            unknown = self.call(srv, "task_ops", {"action":"list","arguments":{"bogus":1}})
            self.assertFalse(unknown["ok"]); self.assertIn("unknown arguments", unknown["error"])
            term = self.call(srv, "terminal_ops", {"action":"list","arguments":{}})
            self.assertTrue(term["ok"], term)
        finally:
            srv.close()

    def test_legacy_surface_env(self):
        srv = IsolatedServer(True, extra_env={"MCP_COMPACT_TOOLS":"0"})
        try:
            status, headers, body = srv.request(envelope("tools/list"), auth={"Authorization":f"Bearer {srv.key}"}, headers={"Mcp-Method":"tools/list"})
            self.assertEqual(status, 200, body)
            names = {t["name"] for t in body["result"]["tools"]}
            self.assertEqual(len(names), 29)
            self.assertIn("write_file", names); self.assertNotIn("file_ops", names)
        finally:
            srv.close()

if __name__ == "__main__":
    unittest.main()
