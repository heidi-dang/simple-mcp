"""MCP Tasks extension (io.modelcontextprotocol/tasks, SEP-2663) and legacy deprecations."""

from __future__ import annotations

import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import test_mcp_protocol as base

import mcp_tasks_ext as ext
import tasks

EXT = ext.EXTENSION_ID
EXT_CAPS = {"extensions": {EXT: {}}}
LEGACY_TASK_CAPS = {"tasks": {"list": {}, "cancel": {}, "requests": {"tools": {"call": {}}}}}
TERMINAL = {"completed", "failed", "cancelled"}


def modern(method, *, caps=EXT_CAPS, request_id="req-1", **params):
    payload = base.envelope(method, **params)
    payload["id"] = request_id
    payload["params"]["_meta"][base.CAPS_KEY] = copy.deepcopy(caps)
    return payload


class TasksExtensionHttpTests(base.ProtocolAssertions, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = base.IsolatedServer(authenticated=True, extra_keys=1, extra_env={"MCP_TASKS_EXTENSION_ENABLED": "1"})

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    # helpers -----------------------------------------------------------
    def result(self, response):
        status, headers, body = response
        self.assertEqual(status, 200, body)
        self.assertNotIn("error", body)
        self.assertNotIn("mcp-session-id", headers)
        return body["result"]

    def call(self, arguments, *, tool="run_command", caps=EXT_CAPS, **kwargs):
        return self.post(modern("tools/call", caps=caps, name=tool, arguments=arguments), **kwargs)

    def task_request(self, method, task_id, *, caps=EXT_CAPS, auth=None, name=None, **params):
        headers = {"Mcp-Name": task_id if name is None else name}
        payload = modern(method, caps=caps, taskId=task_id, **params)
        return self.post(payload, headers=headers, **({"auth": auth} if auth else {}))

    def start(self, command, timeout=60):
        created = self.result(self.call({"command": command, "cwd": str(self.srv.home), "timeout": timeout}))
        self.assertEqual(created["resultType"], "task", created)
        return created

    def get(self, task_id):
        return self.result(self.task_request("tasks/get", task_id))

    def wait_terminal(self, task_id, seconds=20):
        deadline = time.monotonic() + seconds
        while True:
            task = self.get(task_id)
            if task["status"] in TERMINAL or time.monotonic() > deadline:
                return task
            time.sleep(0.2)

    # discovery and advertisement -----------------------------------------
    def test_discover_advertises_extension_only_in_modern_era(self):
        caps = self.result(self.post(base.envelope()))["capabilities"]
        self.assertEqual(caps["extensions"], {EXT: {}})
        self.assertNotIn("tasks", caps)  # legacy capability is not advertised alongside the extension

        init = base.legacy(
            "initialize", protocolVersion="2025-11-25", capabilities={}, clientInfo={"name": "legacy", "version": "1"}
        )
        status, _, body = self.post(init, version=None)
        self.assertEqual(status, 200, body)
        self.assertNotIn("extensions", body["result"]["capabilities"])
        self.assertNotIn("tasks", body["result"]["capabilities"])

        tools = self.result(self.post(base.envelope("tools/list")))["tools"]
        self.assertFalse(any("execution" in tool for tool in tools))

    # lifecycle ------------------------------------------------------------
    def test_task_lifecycle_completed_result_and_frozen_terminal_state(self):
        created = self.start("sleep 0.5; echo task-ext-marker")
        task_id = created["taskId"]
        self.assertTrue(task_id.startswith("mcpt_") and len(task_id) >= 30)
        self.assertEqual(created["status"], "working")
        self.assertEqual(created["ttlMs"], ext.DEFAULT_TTL_MS)
        self.assertEqual(created["pollIntervalMs"], ext.POLL_INTERVAL_MS)
        for key in ("createdAt", "lastUpdatedAt"):
            self.assertTrue(created[key].endswith("Z"))
        self.assertNotIn("content", created)

        # Durable before the response: tasks/get resolves immediately.
        first = self.get(task_id)
        self.assertEqual(first["resultType"], "complete")
        self.assertIn(first["status"], {"working", "completed"})

        done = self.wait_terminal(task_id)
        self.assertEqual(done["status"], "completed", done)
        self.assertNotIn("pollIntervalMs", done)
        self.assertNotIn("error", done)
        result = done["result"]
        self.assertFalse(result["isError"])
        structured = result["structuredContent"]
        self.assertTrue(structured["ok"])
        self.assertEqual(structured["exit_code"], 0)
        self.assertEqual(structured["tool"], "run_command")
        self.assertIn("task-ext-marker", structured["output"])
        self.assertTrue(tasks.TASK_ID_RE.match(structured["task_id"]))

        # Terminal states never change; cancelling a terminal task is an ack (SEP-2663) with no effect.
        ack = self.result(self.task_request("tasks/cancel", task_id))
        self.assertEqual(set(ack) - {"_meta"}, {"resultType"})
        self.assertEqual(ack["resultType"], "complete")
        again = self.get(task_id)
        self.assertEqual(again["status"], "completed")
        self.assertEqual(again["lastUpdatedAt"], done["lastUpdatedAt"])
        self.assertEqual(again["result"], done["result"])

    def test_tool_level_failure_is_completed_not_failed(self):
        task_id = self.start("echo boom >&2; exit 3")["taskId"]
        done = self.wait_terminal(task_id)
        self.assertEqual(done["status"], "completed", done)
        self.assertNotIn("error", done)
        self.assertFalse(done["result"]["isError"])
        self.assertFalse(done["result"]["structuredContent"]["ok"])
        self.assertEqual(done["result"]["structuredContent"]["exit_code"], 3)

    def test_run_tests_is_augmented(self):
        created = self.result(self.call(
            {"path": str(self.srv.home), "test_command": "echo run-tests-marker", "timeout": 60}, tool="run_tests"
        ))
        self.assertEqual(created["resultType"], "task", created)
        done = self.wait_terminal(created["taskId"])
        self.assertEqual(done["status"], "completed", done)
        self.assertEqual(done["result"]["structuredContent"]["tool"], "run_tests")
        self.assertIn("run-tests-marker", done["result"]["structuredContent"]["output"])

    def test_cancel_working_task(self):
        task_id = self.start("sleep 30")["taskId"]
        ack = self.result(self.task_request("tasks/cancel", task_id))
        self.assertEqual(ack["resultType"], "complete")
        self.assertEqual(set(ack) - {"_meta"}, {"resultType"})
        done = self.wait_terminal(task_id)
        self.assertEqual(done["status"], "cancelled", done)
        self.assertNotIn("result", done)
        self.assertNotIn("error", done)
        self.assertEqual(self.get(task_id)["status"], "cancelled")

    def test_update_is_acknowledged_and_unknown_keys_ignored(self):
        task_id = self.start("sleep 0.2")["taskId"]
        ack = self.result(self.task_request("tasks/update", task_id, inputResponses={"never-issued": {"action": "accept"}}))
        self.assertEqual(ack["resultType"], "complete")
        self.wait_terminal(task_id)
        # tasks/update requires inputResponses.
        self.assert_rpc_error(self.task_request("tasks/update", task_id), -32602, status=200)

    # server-directed augmentation policy -----------------------------------
    def test_requests_that_stay_synchronous(self):
        cwd = str(self.srv.home)
        cases = {
            "no extension declared": ({"command": "echo sync", "cwd": cwd, "timeout": 60}, {}),
            "legacy tasks capability only": ({"command": "echo sync", "cwd": cwd, "timeout": 60}, LEGACY_TASK_CAPS),
            "short timeout": ({"command": "echo sync", "cwd": cwd, "timeout": 5}, EXT_CAPS),
            "default timeout": ({"command": "echo sync", "cwd": cwd}, EXT_CAPS),
        }
        for label, (arguments, caps) in cases.items():
            with self.subTest(label):
                result = self.result(self.call(arguments, caps=caps))
                self.assertEqual(result["resultType"], "complete", result)
                self.assertEqual(result["structuredContent"]["stdout"], "sync\n")

        # The removed 2025-11-25 'task' request param is ignored, not an opt-in.
        payload = modern("tools/call", caps={}, name="run_command",
                         arguments={"command": "echo sync", "cwd": cwd, "timeout": 60}, task={"ttl": 1000})
        self.assertEqual(self.result(self.post(payload))["resultType"], "complete")

        # Explicit tool-level background keeps the existing task_id contract.
        bg = self.result(self.call({"command": "true", "cwd": cwd, "timeout": 60, "background": True}))
        self.assertEqual(bg["resultType"], "complete")
        self.assertTrue(tasks.TASK_ID_RE.match(bg["structuredContent"]["task_id"]))

        # Errors before anything starts are returned exactly like the synchronous call.
        bad = self.result(self.call({"command": "true", "cwd": str(self.srv.home / "missing"), "timeout": 60}))
        self.assertEqual(bad["resultType"], "complete")
        self.assertFalse(bad["structuredContent"]["ok"])

        # Legacy clients never see task handles.
        status, _, body = self.post(
            base.legacy("tools/call", name="run_command", arguments={"command": "echo sync", "cwd": cwd, "timeout": 60}),
            version="2025-11-25",
        )
        self.assertEqual(status, 200, body)
        self.assertNotIn("taskId", body["result"])
        self.assertEqual(body["result"]["structuredContent"]["stdout"], "sync\n")

    # protocol errors ---------------------------------------------------------
    def test_task_method_errors(self):
        task_id = self.start("sleep 0.2")["taskId"]
        for method in ("tasks/get", "tasks/cancel", "tasks/update"):
            extra = {"inputResponses": {}} if method == "tasks/update" else {}
            with self.subTest(method=method):
                # Unknown id: -32602.
                self.assert_rpc_error(self.task_request(method, "mcpt_unknown", **extra), -32602, status=200)
                # Another API key cannot see the task: indistinguishable from unknown.
                other = {"Authorization": f"Bearer {self.srv.extra_keys[0]}"}
                self.assert_rpc_error(self.task_request(method, task_id, auth=other, **extra), -32602, status=200)
                # Clients that did not declare the extension (including legacy-capability-only ones): -32021.
                for caps in ({}, LEGACY_TASK_CAPS):
                    error = self.assert_rpc_error(self.task_request(method, task_id, caps=caps, **extra), -32021)
                    self.assertEqual(error["data"]["requiredCapabilities"], {"extensions": {EXT: {}}})
                # Mcp-Name must mirror params.taskId.
                self.assert_rpc_error(self.task_request(method, task_id, name="other", **extra), -32020)
                payload = modern(method, taskId=task_id, **extra)
                self.assert_rpc_error(self.post(payload), -32020)
                # Missing or non-string taskId.
                payload = modern(method, **extra)
                self.assert_rpc_error(self.post(payload), -32602, status=200)
                # A non-string taskId can never equal the Mcp-Name header (SDK header ladder).
                payload = modern(method, taskId=7, **extra)
                self.assert_rpc_error(self.post(payload, headers={"Mcp-Name": "7"}), -32020)
        self.wait_terminal(task_id)

    def test_removed_and_legacy_methods_in_modern_era(self):
        # SEP-2663 removes tasks/result and tasks/list; SEP-2575 removes the handshake,
        # ping, logging/setLevel and resources/(un)subscribe.
        removed = {
            "tasks/result": {"taskId": "mcpt_x"},
            "tasks/list": {},
            "initialize": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "x", "version": "1"}},
            "ping": {},
            "logging/setLevel": {"level": "info"},
            "resources/subscribe": {"uri": "file:///tmp"},
            "resources/unsubscribe": {"uri": "file:///tmp"},
        }
        for method, params in removed.items():
            for name in (None, params.get("taskId")):
                with self.subTest(method=method, mcp_name=name):
                    headers = {"Mcp-Name": name} if name else None
                    self.assert_rpc_error(self.post(modern(method, **params), headers=headers), -32601, status=404)

    def test_extension_methods_do_not_exist_for_legacy_clients(self):
        for version in ("2025-06-18", "2025-11-25"):
            for method in ("tasks/get", "tasks/cancel", "tasks/update", "tasks/result", "tasks/list"):
                with self.subTest(version=version, method=method):
                    status, _, body = self.post(base.legacy(method, taskId="mcpt_x", inputResponses={}), version=version)
                    self.assertEqual(status, 200, body)
                    self.assertEqual(body["error"]["code"], -32601, body)
            status, _, body = self.post(base.legacy("ping"), version=version)
            self.assertEqual((status, body["result"]), (200, {}))


class TaskStoreUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="simple-mcp-ext-tasks-")
        self.path = Path(self.tmp.name) / "ext_tasks.json"
        self.store = ext.TaskStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def registry(self, status, **fields):
        return {"id": "task_0123456789abcdef", "status": status, "exit_code": fields.pop("exit_code", None),
                "output_tail": "out", "cwd": "/w", "command": "cmd", **fields}

    def refreshed(self, rec, live):
        with mock.patch.object(tasks, "get_status", return_value=live):
            return self.store.refresh(rec)

    def test_persistence_principal_binding_and_unguessable_ids(self):
        a = self.store.create(tool="run_command", registry_id="task_0123456789abcdef", principal="api-key:a")
        b = self.store.create(tool="run_command", registry_id="task_0123456789abcdef", principal="api-key:a")
        self.assertNotEqual(a["id"], b["id"])
        self.assertGreaterEqual(len(a["id"]) - len("mcpt_"), 32)
        self.assertEqual(oct(self.path.stat().st_mode & 0o777), "0o600")
        reloaded = ext.TaskStore(self.path)
        abandoned = reloaded.lookup(a["id"], "api-key:a")
        self.assertEqual(abandoned["status"], "failed")
        self.assertIn("not resumed", abandoned["status_message"])
        for principal in ("api-key:b", None):
            with self.assertRaises(ext.MCPError) as caught:
                reloaded.lookup(a["id"], principal)
            self.assertEqual(caught.exception.error.code, -32602)

    def test_expired_task_is_not_found_and_purged(self):
        rec = self.store.create(tool="run_tests", registry_id="task_0123456789abcdef", principal="api-key:fixture")
        with mock.patch.object(ext.time, "time", return_value=rec["created_epoch"] + ext.DEFAULT_TTL_MS / 1000 + 1):
            with self.assertRaises(ext.MCPError) as caught:
                self.store.lookup(rec["id"], "api-key:fixture")
        self.assertIn("expired", caught.exception.error.message)
        with self.assertRaises(ext.MCPError):
            self.store.lookup(rec["id"], "api-key:fixture")

    def test_status_mapping_and_terminal_freeze(self):
        cases = [
            ("running", {}, "working"),
            ("queued", {}, "working"),
            ("completed", {"exit_code": 0}, "completed"),
            ("failed", {"exit_code": 2}, "completed"),
            ("timeout", {"exit_code": -9}, "completed"),
            ("cancelled", {"exit_code": -15}, "cancelled"),
            ("interrupted", {}, "failed"),
        ]
        for registry_status, fields, expected in cases:
            with self.subTest(registry_status):
                rec = self.store.create(tool="run_command", registry_id="task_0123456789abcdef", principal="api-key:fixture")
                rec = self.refreshed(rec, self.registry(registry_status, **dict(fields)))
                view = ext.detailed(rec)
                self.assertEqual(view["status"], expected)
                self.assertEqual(view["resultType"], "complete")
                self.assertEqual("result" in view, expected == "completed")
                self.assertEqual("error" in view, expected == "failed")
                self.assertEqual("pollIntervalMs" in view, expected == "working")
                if expected == "completed":
                    structured = view["result"]["structuredContent"]
                    self.assertEqual(structured["ok"], registry_status == "completed")
                    self.assertEqual(structured["timed_out"], registry_status == "timeout")
                    self.assertFalse(view["result"]["isError"])
                if expected == "failed":
                    self.assertEqual(view["error"]["code"], -32603)
                if expected in TERMINAL:
                    frozen = self.refreshed(rec, self.registry("running"))
                    self.assertEqual(ext.detailed(frozen), view)

    def test_missing_registry_record_fails_with_internal_error(self):
        rec = self.store.create(tool="opencode_task", registry_id="task_0123456789abcdef", principal="api-key:fixture")
        view = ext.detailed(self.refreshed(rec, None))
        self.assertEqual(view["status"], "failed")
        self.assertEqual(view["error"]["code"], -32603)

    def test_augmentation_policy(self):
        policy = ext.augmentation_arguments
        self.assertIsNone(policy("read_file", {"path": "x"}))
        self.assertIsNone(policy("run_command", {"command": "x"}))  # default 30s stays synchronous
        self.assertIsNone(policy("run_command", {"command": "x", "timeout": 59}))
        self.assertEqual(policy("run_command", {"command": "x", "timeout": 60}),
                         {"command": "x", "timeout": 60, "background": True})
        self.assertIsNone(policy("run_command", {"command": "x", "timeout": 600, "background": True}))
        self.assertIsNone(policy("run_command", {"command": "x", "timeout": 600, "idempotency_key": "k"}))
        self.assertIsNone(policy("run_command", {"command": "x", "timeout": "600"}))
        self.assertEqual(policy("run_tests", {}), {"background": True})
        self.assertEqual(policy("opencode_task", {"prompt": "p"}), {"prompt": "p"})
        self.assertEqual(policy("opencode_task", {"prompt": "p", "idempotency_key": "k"}),
                         {"prompt": "p", "idempotency_key": "k"})


if __name__ == "__main__":
    unittest.main()


class DefensiveControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="simple-mcp-defensive-")
        self.path = Path(self.tmp.name) / "ext_tasks.json"
        self.store = ext.TaskStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_disabled_by_default_and_fail_closed_identity(self):
        self.assertFalse(ext.extension_enabled({}))
        self.assertFalse(ext.extension_enabled({"MCP_TASKS_EXTENSION_ENABLED": "0"}))
        self.assertTrue(ext.extension_enabled({"MCP_TASKS_EXTENSION_ENABLED": "1"}))
        for principal, identity in [
            (None, None),
            ("api-key:a", {"principal": "api-key:a", "revoked": True}),
            ("api-key:a", {"principal": "api-key:a", "expires_epoch": 1}),
            ("api-key:a", {"principal": "api-key:b"}),
        ]:
            with self.assertRaises(ext.MCPError):
                self.store.create(tool="run_command", registry_id="task_0123456789abcdef", principal=principal, identity=identity)

    def test_per_caller_request_and_record_limits_and_redacted_audit(self):
        with mock.patch.object(ext, "MAX_RECORDS_PER_CALLER", 2):
            self.store.create(tool="run_command", registry_id="task_0123456789abcdef", principal="api-key:secret-fixture")
            self.store.create(tool="run_command", registry_id="task_0123456789abcdef", principal="api-key:secret-fixture")
            with self.assertRaises(ext.MCPError):
                self.store.create(tool="run_command", registry_id="task_0123456789abcdef", principal="api-key:secret-fixture")
        with mock.patch.object(ext, "MAX_REQUESTS_PER_CALLER", 1):
            store = ext.TaskStore(Path(self.tmp.name) / "rate.json")
            store.check_request("api-key:rate")
            with self.assertRaises(ext.MCPError):
                store.check_request("api-key:rate")
        audit = self.store.audit_path.read_text(encoding="utf-8")
        self.assertIn('"event": "created"', audit)
        self.assertNotIn("secret-fixture", audit)
        self.assertNotIn("task_0123456789abcdef", audit)

    def test_restart_discards_expired_and_terminalizes_abandoned(self):
        abandoned = self.store.create(tool="run_command", registry_id="task_0123456789abcdef", principal="api-key:a")
        expired = self.store.create(tool="run_command", registry_id="task_0123456789abcdef", principal="api-key:a")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        data[expired["id"]]["created_epoch"] -= ext.DEFAULT_TTL_MS / 1000 + 1
        self.path.write_text(json.dumps(data), encoding="utf-8")
        reloaded = ext.TaskStore(self.path)
        self.assertEqual(reloaded.lookup(abandoned["id"], "api-key:a")["status"], "failed")
        with self.assertRaises(ext.MCPError):
            reloaded.lookup(expired["id"], "api-key:a")


class MockTransportControlTests(unittest.IsolatedAsyncioTestCase):
    def ctx(self, token="fixture-token"):
        import types
        return types.SimpleNamespace(
            protocol_version="2026-07-28",
            session=types.SimpleNamespace(client_capabilities=types.SimpleNamespace(extensions={EXT: {}})),
            request=types.SimpleNamespace(headers=types.SimpleNamespace(raw=[(b"authorization", f"Bearer {token}".encode())])),
        )

    async def test_revocation_expiry_admission_and_audit_each_operation(self):
        import hashlib
        principal = "api-key:" + hashlib.sha256(b"fixture-token").hexdigest()
        state = {"identity": {"principal": principal}}
        with tempfile.TemporaryDirectory() as tmp:
            store = ext.TaskStore(Path(tmp) / "ext_tasks.json")
            extension = ext.TasksExtension(store, identity_provider=lambda p: state["identity"])
            calls = []
            async def mock_call(name, arguments):
                calls.append((name, arguments))
                return type("R", (), {"structured_content": {"ok": True, "task_id": "task_0123456789abcdef"}})()
            extension.bind(mock_call)
            params = ext.CallToolRequestParams(name="run_command", arguments={"command": "inert", "timeout": 60})
            created = await extension.intercept_tool_call(params, self.ctx(), lambda ctx: None)
            self.assertEqual(len(calls), 1)
            task_id = created["taskId"]
            with mock.patch.object(tasks, "get_status", return_value={"id": "task_0123456789abcdef", "status": "running", "exit_code": None, "output_tail": "", "cwd": "/fixture", "command": "inert"}):
                await extension._get(self.ctx(), ext.TaskIdParams(task_id=task_id))
            await extension._update(self.ctx(), ext.UpdateTaskParams(task_id=task_id, input_responses={}))
            for identity in ({"principal": principal, "revoked": True}, {"principal": principal, "expires_epoch": 1}):
                state["identity"] = identity
                for operation in (
                    lambda: extension._get(self.ctx(), ext.TaskIdParams(task_id=task_id)),
                    lambda: extension._update(self.ctx(), ext.UpdateTaskParams(task_id=task_id, input_responses={})),
                    lambda: extension._cancel(self.ctx(), ext.TaskIdParams(task_id=task_id)),
                    lambda: extension.intercept_tool_call(params, self.ctx(), lambda ctx: None),
                ):
                    with self.assertRaises(ext.MCPError):
                        await operation()
            self.assertEqual(len(calls), 1)  # admission denied before mock side effects
            state["identity"] = {"principal": principal}
            with mock.patch.object(tasks, "cancel_task", return_value={}), mock.patch.object(tasks, "get_status", return_value={"id": "task_0123456789abcdef", "status": "running", "exit_code": None, "output_tail": "", "cwd": "/fixture", "command": "inert"}):
                await extension._cancel(self.ctx(), ext.TaskIdParams(task_id=task_id))
            audit = store.audit_path.read_text(encoding="utf-8")
            for event in ("created", "retrieved", "updated", "denied", "cancel_requested"):
                self.assertIn(f'"event": "{event}"', audit)
            self.assertNotIn("fixture-token", audit)

    def test_active_concurrency_distinct_from_retained_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ext.TaskStore(Path(tmp) / "ext_tasks.json")
            with mock.patch.object(ext, "MAX_ACTIVE_PER_CALLER", 1), mock.patch.object(ext, "MAX_RECORDS_PER_CALLER", 10):
                store.create(tool="run_command", registry_id="task_0123456789abcdef", principal="api-key:a")
                with self.assertRaises(ext.MCPError):
                    store.admit("api-key:a")
                self.assertEqual(store.admit("api-key:b"), "api-key:b")


class FinalFixtureControlTests(unittest.IsolatedAsyncioTestCase):
    def ctx(self):
        import types
        return types.SimpleNamespace(
            protocol_version="2026-07-28",
            session=types.SimpleNamespace(client_capabilities=types.SimpleNamespace(extensions={EXT: {}})),
            request=types.SimpleNamespace(headers=types.SimpleNamespace(raw=[(b"authorization", b"Bearer fixture-token")])),
        )

    async def test_unknown_and_provider_failure_deny_every_operation(self):
        import hashlib
        principal = "api-key:" + hashlib.sha256(b"fixture-token").hexdigest()
        for provider in (lambda p: None, lambda p: {"principal": "api-key:unknown"}, lambda p: (_ for _ in ()).throw(RuntimeError("fixture failure"))):
            with tempfile.TemporaryDirectory() as tmp:
                store = ext.TaskStore(Path(tmp) / "ext_tasks.json")
                rec = store.create(tool="run_command", registry_id="task_0123456789abcdef", principal=principal)
                extension = ext.TasksExtension(store, identity_provider=provider)
                calls = []
                async def mock_call(name, arguments):
                    calls.append(name)
                    return type("R", (), {"structured_content": {"ok": True, "task_id": "task_0123456789abcdef"}})()
                extension.bind(mock_call)
                operations = (
                    lambda: extension._get(self.ctx(), ext.TaskIdParams(task_id=rec["id"])),
                    lambda: extension._update(self.ctx(), ext.UpdateTaskParams(task_id=rec["id"], input_responses={})),
                    lambda: extension._cancel(self.ctx(), ext.TaskIdParams(task_id=rec["id"])),
                    lambda: extension.intercept_tool_call(ext.CallToolRequestParams(name="run_command", arguments={"command": "inert", "timeout": 60}), self.ctx(), lambda ctx: None),
                )
                for operation in operations:
                    with self.assertRaises(ext.MCPError):
                        await operation()
                self.assertEqual(calls, [])

    async def test_concurrent_admission_never_exceeds_active_limit(self):
        import asyncio, hashlib
        principal = "api-key:" + hashlib.sha256(b"fixture-token").hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            store = ext.TaskStore(Path(tmp) / "ext_tasks.json")
            extension = ext.TasksExtension(store, identity_provider=lambda p: {"principal": principal})
            calls = []
            async def mock_call(name, arguments):
                calls.append(name)
                await asyncio.sleep(0.05)
                return type("R", (), {"structured_content": {"ok": True, "task_id": "task_0123456789abcdef"}})()
            extension.bind(mock_call)
            params = ext.CallToolRequestParams(name="run_command", arguments={"command": "inert", "timeout": 60})
            with mock.patch.object(ext, "MAX_ACTIVE_PER_CALLER", 2):
                results = await asyncio.gather(*(extension.intercept_tool_call(params, self.ctx(), lambda ctx: None) for _ in range(5)), return_exceptions=True)
            self.assertEqual(sum(isinstance(r, dict) for r in results), 2)
            self.assertEqual(sum(isinstance(r, ext.MCPError) for r in results), 3)
            self.assertEqual(len(calls), 2)

    def test_strict_ttl_cleanup_completion_audit_and_public_denial(self):
        self.assertFalse(ext.extension_enabled({"MCP_TASKS_EXTENSION_ENABLED": "1", "MCP_TASKS_PUBLIC_MODE": "1"}))
        with tempfile.TemporaryDirectory() as tmp:
            store = ext.TaskStore(Path(tmp) / "ext_tasks.json")
            rec = store.create(tool="run_command", registry_id="task_0123456789abcdef", principal="api-key:a")
            self.assertEqual(rec["ttl_ms"], ext.DEFAULT_TTL_MS)
            with mock.patch.object(tasks, "get_status", return_value={"id": "task_0123456789abcdef", "status": "completed", "exit_code": 0, "output_tail": "done", "cwd": "/fixture", "command": "inert"}):
                done = store.refresh(rec)
            self.assertEqual(done["status"], "completed")
            audit = store.audit_path.read_text(encoding="utf-8")
            self.assertIn('"event": "transition"', audit)
            self.assertIn('"event": "terminal"', audit)
            expiring = store.create(tool="run_command", registry_id="task_0123456789abcdef", principal="api-key:a")
            with mock.patch.object(ext.time, "time", return_value=expiring["created_epoch"] + ext.DEFAULT_TTL_MS / 1000):
                with self.assertRaises(ext.MCPError):
                    store.lookup(expiring["id"], "api-key:a")
            self.assertIn('"event": "expired_cleanup"', store.audit_path.read_text(encoding="utf-8"))


class PublicRouteAndFallbackTests(unittest.IsolatedAsyncioTestCase):
    def ctx(self, public=False):
        import types
        raw=[(b"authorization",b"Bearer fixture-token")]
        if public: raw.append((b"cf-ray",b"fixture"))
        return types.SimpleNamespace(protocol_version="2026-07-28",session=types.SimpleNamespace(client_capabilities=types.SimpleNamespace(extensions={EXT:{}})),request=types.SimpleNamespace(headers=types.SimpleNamespace(raw=raw)))
    async def test_public_route_synchronous_and_task_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=ext.TaskStore(Path(tmp)/"ext_tasks.json"); extension=ext.TasksExtension(store)
            calls=[]
            async def mock_call(name,args): calls.append(name); return type("R",(),{"structured_content":{"ok":True,"task_id":"task_0123456789abcdef"}})()
            extension.bind(mock_call)
            async def call_next(ctx): return {"sync":True}
            result=await extension.intercept_tool_call(ext.CallToolRequestParams(name="run_command",arguments={"command":"inert","timeout":60}),self.ctx(True),call_next)
            self.assertEqual(result,{"sync":True}); self.assertEqual(calls,[])
            with self.assertRaises(ext.MCPError): await extension._get(self.ctx(True),ext.TaskIdParams(task_id="x"))
    async def test_tool_error_does_not_reexecute(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=ext.TaskStore(Path(tmp)/"ext_tasks.json"); extension=ext.TasksExtension(store); calls=[]
            async def mock_call(name,args): calls.append(name); raise ext.ToolError("bad args")
            extension.bind(mock_call)
            async def call_next(ctx): calls.append("next"); return {"sync":True}
            result=await extension.intercept_tool_call(ext.CallToolRequestParams(name="run_command",arguments={"command":"inert","timeout":60}),self.ctx(),call_next)
            self.assertTrue(result["isError"]); self.assertEqual(calls,["run_command"])
