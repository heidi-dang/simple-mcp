"""Outbound @grok and @muse mention webhook dispatcher.
Standard Webhooks HMAC-SHA256 signing, 202 Accepted async start, pointer-only payload,
(task_id, round, submission_hash) deduplication, max_rounds guard, and bot echo filtering."""
from datetime import datetime, timezone
from pathlib import Path
import base64
import hashlib
import hmac
import os
import re
import secrets
import sys
import threading
import time

from collaboration import ROOM_ID
from mcp_events import default_http_post, sign_standard_webhook

DEFAULT_GROK_WEBHOOK_URL = "https://api2.cursor.sh/automations/webhook/2f8d91aa-d2a0-566b-b2af-824be80289f4"
DEFAULT_GROK_SECRET_FILE = Path("/home/asus/.config/ai-workflow-chat/grok-webhook.secret")
DEFAULT_MUSE_WEBHOOK_URL = "http://127.0.0.1:8766/api/muse-webhook"
DEFAULT_MUSE_SECRET_FILE = Path("/home/asus/.config/ai-workflow-chat/muse-webhook.secret")
DEFAULT_MAX_ROUNDS = 5
MENTION_RES = {
    "grok": re.compile(r"(?i)(?:^|\s)@grok(?:\b|$)"),
    "muse": re.compile(r"(?i)(?:^|\s)@muse(?:\b|$)"),
}
MENTION_RE = MENTION_RES["grok"]
# Echo filtering is per target: only that agent's own messages are skipped, so
# Dot can wake either agent and Muse can wake Grok (and vice versa).
ECHO_AUTHORS = {
    "grok": frozenset({"grok", "ai · grok"}),
    "muse": frozenset({"muse", "ai · muse"}),
}
GROK_ECHO_AUTHORS = ECHO_AUTHORS["grok"]
MUSE_ECHO_AUTHORS = ECHO_AUTHORS["muse"]


def _env_bool(name, default=True):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _log(msg):
    print(f"[mention-webhook] {msg}", file=sys.stderr, flush=True)


class OutboundGrokWebhook:
    def __init__(
        self,
        room,
        participants,
        enabled=None,
        url=None,
        secret_file=None,
        max_rounds=None,
        transport=None,
        muse_enabled=None,
        muse_url=None,
        muse_secret_file=None,
        muse_max_rounds=None,
    ):
        self.room = room
        self.p = participants
        self.db = room.db
        self.lock = room.lock
        self.enabled = _env_bool("GROK_WEBHOOK_ENABLED", True) if enabled is None else bool(enabled)
        self.url = (os.getenv("GROK_WEBHOOK_URL") or DEFAULT_GROK_WEBHOOK_URL) if url is None else url
        self.secret_file = Path(os.getenv("GROK_WEBHOOK_SECRET_FILE") or str(DEFAULT_GROK_SECRET_FILE)) if secret_file is None else Path(secret_file)
        if max_rounds is None:
            try:
                self.max_rounds = max(1, int(os.getenv("GROK_WEBHOOK_MAX_ROUNDS", str(DEFAULT_MAX_ROUNDS))))
            except ValueError:
                self.max_rounds = DEFAULT_MAX_ROUNDS
        else:
            self.max_rounds = max(1, int(max_rounds))
        if muse_max_rounds is None:
            try:
                muse_rounds = max(1, int(os.getenv("MUSE_WEBHOOK_MAX_ROUNDS", str(DEFAULT_MAX_ROUNDS))))
            except ValueError:
                muse_rounds = DEFAULT_MAX_ROUNDS
        else:
            muse_rounds = max(1, int(muse_max_rounds))
        self.targets = {
            "grok": {
                "enabled": self.enabled,
                "url": self.url,
                "secret_file": self.secret_file,
                "max_rounds": self.max_rounds,
            },
            "muse": {
                "enabled": _env_bool("MUSE_WEBHOOK_ENABLED", True) if muse_enabled is None else bool(muse_enabled),
                "url": (os.getenv("MUSE_WEBHOOK_URL") or DEFAULT_MUSE_WEBHOOK_URL) if muse_url is None else muse_url,
                "secret_file": Path(os.getenv("MUSE_WEBHOOK_SECRET_FILE") or str(DEFAULT_MUSE_SECRET_FILE)) if muse_secret_file is None else Path(muse_secret_file),
                "max_rounds": muse_rounds,
            },
        }
        self.transport = transport or default_http_post
        with self.lock, self.db:
            self.db.executescript("""
CREATE TABLE IF NOT EXISTS outbound_webhook_deliveries(
    id INTEGER PRIMARY KEY,
    target TEXT NOT NULL,
    task_id INTEGER NOT NULL,
    round INTEGER NOT NULL,
    submission_hash TEXT NOT NULL,
    event_id TEXT NOT NULL,
    status TEXT NOT NULL,
    http_status INTEGER,
    created INTEGER NOT NULL,
    UNIQUE(target, task_id, round, submission_hash)
);
CREATE TABLE IF NOT EXISTS muse_webhook_receipts(
    id INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    task_id INTEGER,
    round INTEGER,
    created INTEGER NOT NULL
);
""")

    def _secret_present(self, secret_file=None):
        try:
            st = (secret_file or self.secret_file).stat()
            return st.st_size > 0
        except OSError:
            return False

    def _load_secret(self, secret_file=None):
        try:
            raw = (secret_file or self.secret_file).read_text(encoding="utf-8").strip()
            return raw if raw else None
        except OSError:
            return None

    def status_summary(self):
        targets = {}
        for name, cfg in self.targets.items():
            targets[name] = {
                "enabled": cfg["enabled"],
                "target": f"@{name}",
                "url_configured": bool(cfg["url"]),
                "secret_file": str(cfg["secret_file"]),
                "secret_status": "ready" if self._secret_present(cfg["secret_file"]) else "missing",
                "max_rounds": cfg["max_rounds"],
            }
        # Keep the original top-level Grok fields for existing callers.
        return {**targets["grok"], "targets": targets}

    def log_startup_status(self):
        for name, s in self.status_summary()["targets"].items():
            _log(
                f"config enabled={str(s['enabled']).lower()} target={s['target']} "
                f"url_configured={str(s['url_configured']).lower()} "
                f"max_rounds={s['max_rounds']} secret_status={s['secret_status']} "
                f"secret_file={s['secret_file']}"
            )

    def verify_muse_webhook(self, headers, body):
        """Verify a Standard Webhooks delivery to the local Muse receiver."""
        secret = self._load_secret(self.targets["muse"]["secret_file"])
        if not secret:
            return False
        lowered = {str(k).lower(): str(v) for k, v in dict(headers).items()}
        event_id = lowered.get("webhook-id", "")
        timestamp = lowered.get("webhook-timestamp", "")
        signature = lowered.get("webhook-signature", "")
        if not event_id or not timestamp.isdigit() or not signature.startswith("v1,"):
            return False
        if abs(int(time.time()) - int(timestamp)) > 300:
            return False
        if secret.startswith("whsec_"):
            try:
                key = base64.b64decode(secret[6:], validate=True)
            except Exception:
                return False
        else:
            key = secret.encode("utf-8")
        signed = f"{event_id}.{timestamp}.".encode("utf-8") + body
        expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode("ascii")
        return hmac.compare_digest(signature[3:], expected)

    def record_muse_receipt(self, payload):
        data = payload.get("data") if isinstance(payload, dict) else None
        data = data if isinstance(data, dict) else {}
        event_id = str(payload.get("eventId") or "") if isinstance(payload, dict) else ""
        if not event_id:
            return False
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO muse_webhook_receipts(event_id, task_id, round, created) VALUES(?,?,?,?)",
                (event_id, data.get("task_id"), data.get("round"), int(time.time())),
            )
        return True

    def _is_bot_author(self, author, target="grok"):
        if not isinstance(author, str):
            return True
        norm = author.strip()
        if not norm:
            return True
        return norm.casefold() in ECHO_AUTHORS[target]

    def _resolve_task_id(self, task_id, message_id):
        if isinstance(task_id, int) and task_id > 0:
            return task_id
        with self.lock:
            row = self.db.execute("SELECT COALESCE(MAX(id), 0) FROM work_requests").fetchone()
            latest = int(row[0]) if row else 0
        if latest > 0:
            return latest
        return int(message_id) if isinstance(message_id, int) and message_id > 0 else 0

    def maybe_dispatch(self, author, text, task_id=None, round_num=None, message_id=None, room_id=ROOM_ID, async_mode=True):
        if not isinstance(text, str):
            return {"status": "ignored", "reason": "no_mention"}
        mentioned = [name for name, pattern in MENTION_RES.items() if pattern.search(text)]
        if not mentioned:
            return {"status": "ignored", "reason": "no_mention"}
        results = {
            name: self._dispatch_target(name, author, text, task_id=task_id, round_num=round_num, message_id=message_id, room_id=room_id, async_mode=async_mode)
            for name in mentioned
        }
        if len(results) == 1:
            return next(iter(results.values()))
        statuses = {result.get("status") for result in results.values()}
        status = "queued" if "queued" in statuses else "accepted" if "accepted" in statuses else "skipped"
        return {"status": status, "deliveries": results}

    def _dispatch_target(self, name, author, text, task_id=None, round_num=None, message_id=None, room_id=ROOM_ID, async_mode=True):
        cfg = self.targets[name]
        target = f"@{name}"
        if not cfg["enabled"]:
            return {"status": "skipped", "reason": "disabled", "target": target}
        if self._is_bot_author(author, name):
            _log(f"status=skipped reason=echo_filter target={target} author={author}")
            return {"status": "skipped", "reason": "echo_filter", "target": target}
        if not cfg["url"]:
            _log(f"status=skipped reason=not_configured target={target}")
            return {"status": "skipped", "reason": "not_configured", "target": target}

        resolved_task_id = self._resolve_task_id(task_id, message_id)
        submission_hash = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()

        with self.lock, self.db:
            if round_num is None:
                dup = self.db.execute(
                    "SELECT round, event_id FROM outbound_webhook_deliveries WHERE target=? AND task_id=? AND submission_hash=? ORDER BY id DESC LIMIT 1",
                    (target, resolved_task_id, submission_hash),
                ).fetchone()
                if dup:
                    _log(
                        f"status=skipped reason=duplicate target={target} task_id={resolved_task_id} "
                        f"round={dup['round']} submission_hash={submission_hash[:12]}"
                    )
                    return {
                        "status": "skipped",
                        "reason": "duplicate",
                        "task_id": resolved_task_id,
                        "round": dup["round"],
                        "submission_hash": submission_hash,
                        "target": target,
                    }
                last_round = self.db.execute(
                    "SELECT COALESCE(MAX(round), 0) FROM outbound_webhook_deliveries WHERE target=? AND task_id=?",
                    (target, resolved_task_id),
                ).fetchone()[0]
                resolved_round = int(last_round) + 1
            else:
                resolved_round = int(round_num)
                dup = self.db.execute(
                    "SELECT event_id FROM outbound_webhook_deliveries WHERE target=? AND task_id=? AND round=? AND submission_hash=?",
                    (target, resolved_task_id, resolved_round, submission_hash),
                ).fetchone()
                if dup:
                    _log(
                        f"status=skipped reason=duplicate target={target} task_id={resolved_task_id} "
                        f"round={resolved_round} submission_hash={submission_hash[:12]}"
                    )
                    return {
                        "status": "skipped",
                        "reason": "duplicate",
                        "task_id": resolved_task_id,
                        "round": resolved_round,
                        "submission_hash": submission_hash,
                        "target": target,
                    }

            if resolved_round > cfg["max_rounds"]:
                _log(
                    f"status=skipped reason=max_rounds_exceeded target={target} task_id={resolved_task_id} "
                    f"round={resolved_round} max_rounds={cfg['max_rounds']}"
                )
                return {
                    "status": "skipped",
                    "reason": "max_rounds_exceeded",
                    "task_id": resolved_task_id,
                    "round": resolved_round,
                    "max_rounds": cfg["max_rounds"],
                    "target": target,
                }

            secret = self._load_secret(cfg["secret_file"])
            if not secret:
                _log(
                    f"status=skipped reason=secret_missing target={target} secret_file={cfg['secret_file']} "
                    f"task_id={resolved_task_id} round={resolved_round} submission_hash={submission_hash[:12]}"
                )
                return {
                    "status": "skipped",
                    "reason": "secret_missing",
                    "task_id": resolved_task_id,
                    "round": resolved_round,
                    "submission_hash": submission_hash,
                    "target": target,
                }

            event_id = f"{name}-mention-" + secrets.token_urlsafe(12)
            now = int(time.time())
            cur = self.db.execute(
                """INSERT OR IGNORE INTO outbound_webhook_deliveries
                   (target, task_id, round, submission_hash, event_id, status, http_status, created)
                   VALUES (?, ?, ?, ?, ?, 'queued', NULL, ?)""",
                (target, resolved_task_id, resolved_round, submission_hash, event_id, now),
            )
            if cur.rowcount == 0:
                _log(
                    f"status=skipped reason=duplicate target={target} task_id={resolved_task_id} "
                    f"round={resolved_round} submission_hash={submission_hash[:12]}"
                )
                return {
                    "status": "skipped",
                    "reason": "duplicate",
                    "task_id": resolved_task_id,
                    "round": resolved_round,
                    "submission_hash": submission_hash,
                    "target": target,
                }

        payload = {
            "eventId": event_id,
            "name": f"workflow.{name}_mention",
            "timestamp": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "data": {
                "room_id": room_id,
                "task_id": resolved_task_id,
                "message_id": message_id,
                "target": target,
                "round": resolved_round,
                "submission_hash": submission_hash,
            },
        }

        def _send():
            try:
                headers, body = sign_standard_webhook(
                    event_id,
                    payload,
                    secret,
                    subscription_id=None,
                    strict_whsec=False,
                )
                status_code, _ = self.transport(cfg["url"], headers, body)
            except Exception as exc:
                status_code = 0
                _log(f"status=error target={target} event_id={event_id} task_id={resolved_task_id} round={resolved_round} error={type(exc).__name__}")
            state = "accepted" if 200 <= status_code < 300 else "failed"
            with self.lock, self.db:
                self.db.execute(
                    "UPDATE outbound_webhook_deliveries SET status=?, http_status=? WHERE event_id=?",
                    (state, status_code, event_id),
                )
            _log(
                f"status={state} target={target} http_status={status_code} event_id={event_id} "
                f"task_id={resolved_task_id} round={resolved_round} submission_hash={submission_hash[:12]}"
            )
            return {"status": state, "http_status": status_code, "event_id": event_id, "task_id": resolved_task_id, "round": resolved_round, "submission_hash": submission_hash, "target": target}

        if async_mode:
            t = threading.Thread(target=_send, name=f"{name}-webhook-{event_id}", daemon=True)
            t.start()
            return {"status": "queued", "event_id": event_id, "task_id": resolved_task_id, "round": resolved_round, "submission_hash": submission_hash, "target": target}
        return _send()


OutboundMentionWebhook = OutboundGrokWebhook
