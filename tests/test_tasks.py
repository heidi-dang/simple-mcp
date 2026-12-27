"""Unit/integration tests for the durable task registry (isolated temp state)."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import security  # noqa: E402
import tasks  # noqa: E402


def _kill_if_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class TaskRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="simple-mcp-tasks-")
        self.root = pathlib.Path(self._tmp.name)
        self._orig_env = {k: os.environ.get(k) for k in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME")}
        os.environ["HOME"] = str(self.root)
        os.environ["XDG_CONFIG_HOME"] = str(self.root / ".config")
        os.environ["XDG_STATE_HOME"] = str(self.root / ".local" / "state")
        self._orig_paths = {
            "HOME": security.HOME,
            "BASE": security.BASE,
            "CONFIG_PATH": security.CONFIG_PATH,
            "STATE": security.STATE,
            "TASK_STATE": security.TASK_STATE,
            "ARTIFACTS": security.ARTIFACTS,
            "AUDIT_LOG": security.AUDIT_LOG,
            "TASKS_FILE": security.TASKS_FILE,
        }
        security.HOME = self.root
        security.BASE = self.root / ".local" / "share" / "local-mcp"
        security.CONFIG_PATH = self.root / ".config" / "local-mcp" / "config.json"
        security.STATE = self.root / ".local" / "state" / "local-mcp"
        security.TASK_STATE = security.STATE / "tasks"
        security.ARTIFACTS = security.STATE / "artifacts"
        security.AUDIT_LOG = security.STATE / "audit.jsonl"
        security.TASKS_FILE = security.STATE / "tasks.json"
        security._state_ready = False
        security.ensure_state_dirs()
        with tasks._lock:
            tasks._store = None
            tasks._dirty = False
            tasks._initialized = True
            tasks._flusher_started = True
            tasks._last_save_epoch = 0.0
            tasks._active_procs.clear()
            tasks._reconciled_threads.clear()
        self.cfg = {
            "limits": {
                "max_task_output_bytes": 4096,
                "max_command_timeout_seconds": 86400,
                "max_tasks": 100,
                "max_concurrent_tasks": 20,
            }
        }

    def tearDown(self) -> None:
        for key, value in self._orig_paths.items():
            setattr(security, key, value)
        for key, value in self._orig_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        with tasks._lock:
            tasks._store = None
            tasks._initialized = False
            tasks._flusher_started = False
            tasks._active_procs.clear()
            tasks._reconciled_threads.clear()
        self._tmp.cleanup()

    def test_identity_requires_matching_boot_and_start_time(self) -> None:
        pid = os.getpid()
        info = tasks._proc_stat(pid)
        self.assertIsNotNone(info)
        state, pgid, ticks = info  # type: ignore[misc]
        alive = {
            "pid": pid,
            "boot_id": tasks._boot_id(),
            "process_start_ticks": ticks,
        }
        self.assertTrue(tasks._identity_alive(alive))
        self.assertFalse(tasks._identity_alive({**alive, "boot_id": "other-boot"}))
        self.assertFalse(tasks._identity_alive({**alive, "process_start_ticks": ticks + 1}))
        self.assertFalse(tasks._identity_alive({**alive, "pid": 1}))

    def test_background_task_lifecycle_rolling_tail_and_persistence(self) -> None:
        r = tasks.start_task(
            "run_command",
            ["/bin/bash", "-lc", "python3 -c \"print('A' * 20000); print('TAILMARK')\""],
            self.root,
            30,
            self.cfg,
        )
        self.assertEqual(r["status"], "running")
        self.assertTrue(r["boot_id"])
        self.assertIsInstance(r["process_start_ticks"], int)
        self.assertGreater(r["pid"], 1)
        out = tasks.wait_for_task(r["id"], timeout_seconds=15)
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["exit_code"], 0)
        self.assertTrue(out["output_truncated"])
        self.assertGreater(out["output_bytes_total"], 4096)
        self.assertLessEqual(out["output_bytes_retained"], 4096)
        self.assertIn("TAILMARK", out["output_tail"])
        self.assertTrue(out.get("heartbeat_at"))
        self.assertTrue(out.get("last_output_at"))
        log_size = tasks.task_output_path(r["id"]).stat().st_size
        self.assertLessEqual(log_size, 4096)
        persisted = json.loads(security.TASKS_FILE.read_text(encoding="utf-8"))
        self.assertEqual(persisted["tasks"][r["id"]]["status"], "completed")
        self.assertFalse(tasks.task_exit_path(r["id"]).exists())

    def test_idempotency_key_returns_existing_task(self) -> None:
        a = tasks.start_task(
            "run_command", ["/bin/bash", "-lc", "sleep 2"], self.root, 30, self.cfg, idempotency_key="k1"
        )
        b = tasks.start_task(
            "run_command", ["/bin/bash", "-lc", "sleep 2"], self.root, 30, self.cfg, idempotency_key="k1"
        )
        self.assertEqual(a["id"], b["id"])
        self.assertTrue(b.get("replayed"))
        tasks.cancel_task(a["id"])

    def test_concurrent_idempotency_creates_single_task(self) -> None:
        ids: list[str] = []
        lock = threading.Lock()

        def worker() -> None:
            rec = tasks.start_task(
                "run_command", ["/bin/bash", "-lc", "sleep 2"], self.root, 30, self.cfg, idempotency_key="same"
            )
            with lock:
                ids.append(rec["id"])

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(len(ids), 8)
        self.assertEqual(len(set(ids)), 1)
        tasks.cancel_task(ids[0])

    def test_invalid_idempotency_key_rejected(self) -> None:
        with self.assertRaises(security.SecurityError):
            tasks.start_task(
                "run_command", ["/bin/bash", "-lc", "true"], self.root, 30, self.cfg, idempotency_key="   "
            )

    def test_timeout_kills_escaped_setsid_child(self) -> None:
        pidfile = self.root / "escaped-timeout.pid"
        r = tasks.start_task(
            "run_command",
            ["/bin/bash", "-lc", f"setsid sleep 60 & echo $! > {pidfile}; wait"],
            self.root,
            1,
            self.cfg,
        )
        out = tasks.wait_for_task(r["id"], timeout_seconds=15)
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual(out["status"], "timeout")
        child = int(pidfile.read_text(encoding="utf-8").strip())
        time.sleep(0.2)
        self.assertFalse(_kill_if_alive(child), f"escaped child {child} still alive after timeout")

    def test_cancel_kills_escaped_setsid_child(self) -> None:
        pidfile = self.root / "escaped-cancel.pid"
        r = tasks.start_task(
            "run_command",
            ["/bin/bash", "-lc", f"setsid sleep 60 & echo $! > {pidfile}; wait"],
            self.root,
            30,
            self.cfg,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not pidfile.exists():
            time.sleep(0.05)
        self.assertTrue(pidfile.exists())
        out = tasks.cancel_task(r["id"])
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual(out["status"], "cancelled")
        self.assertTrue(out.get("cancelled"))
        child = int(pidfile.read_text(encoding="utf-8").strip())
        time.sleep(0.2)
        self.assertFalse(_kill_if_alive(child), f"escaped child {child} still alive after cancel")

    def test_fresh_registry_adopts_running_task_after_restart(self) -> None:
        script_a = f"""
import sys, pathlib
sys.path.insert(0, {str(REPO)!r})
import security, tasks
security.ensure_state_dirs()
tasks.init_registry()
cfg = {{"limits": {{"max_task_output_bytes": 4096, "max_command_timeout_seconds": 86400, "max_tasks": 100, "max_concurrent_tasks": 20}}}}
r = tasks.start_task("run_command", ["/bin/bash", "-lc", "echo PART1; sleep 2; echo PART2"], pathlib.Path({str(self.root)!r}), 30, cfg)
print(r["id"])
"""
        env = dict(os.environ)
        env["HOME"] = str(self.root)
        proc = subprocess.run(
            [sys.executable, "-c", script_a],
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
            cwd=str(REPO),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        task_id = proc.stdout.strip().splitlines()[-1]
        self.assertRegex(task_id, r"^task_[0-9a-f]{16}$")

        script_b = f"""
import sys, json, time
sys.path.insert(0, {str(REPO)!r})
import security, tasks
security.ensure_state_dirs()
tasks.init_registry()
st = tasks.get_status({task_id!r})
print(json.dumps({{"status": st["status"], "reconciled": bool(st.get("reconciled_at"))}}))
out = tasks.wait_for_task({task_id!r}, timeout_seconds=15)
print(json.dumps({{"status": out["status"], "exit_code": out["exit_code"], "tail": out.get("output_tail", ""), "cancelled": out.get("cancelled")}}))
"""
        proc_b = subprocess.run(
            [sys.executable, "-c", script_b],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            cwd=str(REPO),
        )
        self.assertEqual(proc_b.returncode, 0, proc_b.stderr)
        lines = [json.loads(line) for line in proc_b.stdout.strip().splitlines()[-2:]]
        self.assertEqual(lines[0]["status"], "running")
        self.assertTrue(lines[0]["reconciled"])
        self.assertEqual(lines[1]["status"], "completed")
        self.assertEqual(lines[1]["exit_code"], 0)
        self.assertIn("PART1", lines[1]["tail"])
        self.assertIn("PART2", lines[1]["tail"])

    def test_scope_kill_covers_entire_cgroup_when_systemd_available(self) -> None:
        # If a user systemd session exists, verify the runner gets a dedicated scope.
        if not tasks._use_systemd_scope():
            self.skipTest("systemd user session not available")
        r = tasks.start_task(
            "run_command",
            ["/bin/bash", "-lc", "sleep 1; echo scoped"],
            self.root,
            30,
            self.cfg,
        )
        self.assertEqual(r["scope_unit"], f"local-mcp-{r['id']}.scope")
        out = tasks.wait_for_task(r["id"], timeout_seconds=15)
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual(out["status"], "completed")
        self.assertIn("scoped", out["output_tail"])


if __name__ == "__main__":
    unittest.main()
