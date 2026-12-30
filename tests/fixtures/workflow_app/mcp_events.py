"""Authenticated 2026-07-28 Streamable HTTP MCP Events (workflow.report_ready).
Reuses the single SQLite database and workflow_notifications outbox with a 24/7 background worker."""
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import base64
import binascii
import hashlib
import hmac
import json
import secrets
import sys
import threading
import time

from collaboration import ROOM_ID, integer

MCP_PROTOCOL_VERSION = "2026-07-28"
SUBSCRIPTION_TTL_SECONDS = 86400  # 24 hours
CALLBACK_FAILED_CODE = -32015
INVALID_PARAMS_CODE = -32602
METHOD_NOT_FOUND_CODE = -32601
INVALID_REQUEST_CODE = -32600
PARSE_ERROR_CODE = -32700

REPORT_READY_EVENT = {
    "name": "workflow.report_ready",
    "description": "A report is ready in the workflow room (read-only pointer payload).",
    "delivery": ["webhook"],
    "inputSchema": {
        "type": "object",
        "properties": {
            "room_id": {"type": "string", "enum": [ROOM_ID]},
            "task_id": {"type": "integer", "minimum": 1},
        },
        "additionalProperties": False,
    },
    "payloadSchema": {
        "type": "object",
        "properties": {
            "report_id": {"type": "integer", "minimum": 1},
            "room_id": {"type": "string"},
            "task_id": {"type": "integer", "minimum": 1},
            "assignment_id": {"type": "integer", "minimum": 1},
        },
        "required": ["report_id", "room_id", "task_id", "assignment_id"],
        "additionalProperties": False,
    },
}


def validate_whsec_secret(raw):
    if not isinstance(raw, str) or not raw.startswith("whsec_"):
        raise ValueError("Signing secret must start with whsec_")
    try:
        key = base64.b64decode(raw[6:], validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Invalid base64 in whsec_ secret") from None
    if not 24 <= len(key) <= 64:
        raise ValueError("Invalid signing secret length (must decode to 24-64 bytes)")
    return key


def sign_standard_webhook(event_id, payload, secret, subscription_id=None, strict_whsec=True):
    if strict_whsec or (isinstance(secret, str) and secret.startswith("whsec_")):
        key = validate_whsec_secret(secret)
    elif isinstance(secret, str) and secret:
        key = secret.encode("utf-8")
    else:
        raise ValueError("Missing signing secret")
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(body) > 262144:
        raise ValueError("Oversized webhook payload")
    ts = str(int(time.time()))
    signed_content = f"{event_id}.{ts}.".encode("utf-8") + body
    sig = base64.b64encode(hmac.new(key, signed_content, hashlib.sha256).digest()).decode("ascii")
    headers = {
        "Content-Type": "application/json",
        "webhook-id": event_id,
        "webhook-timestamp": ts,
        "webhook-signature": f"v1,{sig}",
    }
    if subscription_id is not None:
        headers["X-MCP-Subscription-Id"] = subscription_id
    return headers, body


def validate_webhook_url(url):
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise ValueError("Invalid webhook URL")
    p = urlsplit(url)
    if p.username or p.password or p.fragment or not p.hostname:
        raise ValueError("Invalid webhook URL")
    if p.scheme == "https":
        return url
    if p.scheme == "http" and p.hostname in ("127.0.0.1", "localhost", "::1"):
        return url
    raise ValueError("Webhook URL must use https (or localhost/127.0.0.1 for local testing)")


def default_http_post(url, headers, body, timeout=8):
    req = Request(url, data=body, headers=headers, method="POST")
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read(65536)
            return resp.status, raw
    except HTTPError as e:
        raw = b""
        try:
            raw = e.read(65536)
        except Exception:
            pass
        return e.code, raw
    except (URLError, TimeoutError, OSError) as e:
        return 0, str(e).encode("utf-8", errors="replace")


def _log(msg):
    print(f"[mcp-events] {msg}", file=sys.stderr, flush=True)


class MCPEventsService:
    def __init__(self, room, participants, outbox, transport=None, poll_interval=1.0):
        self.room = room
        self.p = participants
        self.outbox = outbox
        self.db = room.db
        self.lock = room.lock
        self.transport = transport or default_http_post
        self.poll_interval = float(poll_interval)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._worker = None
        self._retries = {}  # (sub_id, notif_id) -> (attempts, next_try_monotonic)
        with self.lock, self.db:
            self.db.executescript("""
CREATE TABLE IF NOT EXISTS mcp_event_subscriptions(
    id TEXT PRIMARY KEY,
    participant_id INTEGER NOT NULL,
    event_name TEXT NOT NULL,
    room_id TEXT NOT NULL,
    task_id INTEGER,
    url TEXT NOT NULL,
    secret TEXT NOT NULL,
    refresh_before INTEGER NOT NULL,
    cursor INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created INTEGER NOT NULL,
    updated INTEGER NOT NULL
);
""")

    def wake(self):
        self._wake.set()

    def start_worker(self):
        if self._worker and self._worker.is_alive():
            return
        self._stop.clear()
        self._worker = threading.Thread(target=self._run_loop, name="mcp-events-worker", daemon=True)
        self._worker.start()

    def stop_worker(self):
        self._stop.set()
        self._wake.set()
        if self._worker and self._worker.is_alive():
            self._worker.join(timeout=3)

    def _run_loop(self):
        while not self._stop.is_set():
            try:
                self.deliver_once()
            except Exception as exc:
                _log(f"worker_error error={type(exc).__name__}")
            self._wake.wait(timeout=self.poll_interval)
            self._wake.clear()

    def active_count(self):
        now = int(time.time())
        with self.lock:
            row = self.db.execute(
                "SELECT count(*) FROM mcp_event_subscriptions WHERE enabled=1 AND refresh_before>?",
                (now,),
            ).fetchone()
            return int(row[0]) if row else 0

    def _sub_id(self, participant_id, name, room_id, task_id, url):
        key = json.dumps([participant_id, name, room_id, task_id, url], separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(key).hexdigest()

    def _parse_filter(self, args):
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise ValueError("Invalid arguments")
        unknown = set(args) - {"room_id", "task_id"}
        if unknown:
            raise ValueError("Unknown filter parameter")
        room_id = args.get("room_id", ROOM_ID)
        if room_id != ROOM_ID:
            raise ValueError("Unsupported room_id")
        task_id = args.get("task_id")
        if task_id is not None and not integer(task_id, 1, 2**53 - 1):
            raise ValueError("Invalid task_id")
        return room_id, task_id

    def _subscribe(self, participant, params):
        if not isinstance(params, dict):
            raise ValueError("Invalid parameters")
        name = params.get("name")
        if name != "workflow.report_ready":
            raise ValueError("Unsupported event name")
        room_id, task_id = self._parse_filter(params.get("arguments"))
        delivery = params.get("delivery")
        if not isinstance(delivery, dict) or delivery.get("mode") != "webhook":
            raise ValueError("delivery.mode must be 'webhook'")
        url = validate_webhook_url(delivery.get("url"))
        secret = delivery.get("secret")
        validate_whsec_secret(secret)

        sid = self._sub_id(participant["id"], name, room_id, task_id, url)
        with self.lock:
            existing = self.db.execute("SELECT 1 FROM mcp_event_subscriptions WHERE id=?", (sid,)).fetchone()
            total = self.db.execute("SELECT count(*) FROM mcp_event_subscriptions").fetchone()[0]
            if total >= 100 and not existing:
                raise ValueError("Subscription capacity reached")

        nonce = secrets.token_urlsafe(32)
        event_id = "verification-" + secrets.token_urlsafe(16)
        headers, body = sign_standard_webhook(
            event_id,
            {"type": "verification", "challenge": nonce},
            secret,
            subscription_id=sid,
            strict_whsec=True,
        )
        status, raw = self.transport(url, headers, body)
        echo = None
        if 200 <= status < 300:
            try:
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict) and isinstance(parsed.get("challenge"), str):
                    echo = parsed["challenge"]
            except Exception:
                echo = None
        if not (200 <= status < 300 and isinstance(echo, str) and hmac.compare_digest(echo, nonce)):
            _log(f"challenge_failed sub={sid[:12]} http_status={status}")
            return None, {"code": CALLBACK_FAILED_CODE, "message": "Webhook callback verification failed"}

        now = int(time.time())
        refresh_before = now + SUBSCRIPTION_TTL_SECONDS
        with self.lock, self.db:
            # Re-check participant is still active
            row = self.db.execute(
                "SELECT id, expires, revoked FROM participants WHERE id=?",
                (participant["id"],),
            ).fetchone()
            if not row or row["revoked"] or row["expires"] <= now:
                raise PermissionError("Participant grant inactive")
            prior = self.db.execute(
                "SELECT cursor, enabled FROM mcp_event_subscriptions WHERE id=?",
                (sid,),
            ).fetchone()
            if prior and prior["enabled"]:
                cursor = prior["cursor"]
            else:
                cursor = self.db.execute("SELECT COALESCE(MAX(id), 0) FROM workflow_notifications").fetchone()[0]
            self.db.execute(
                """INSERT INTO mcp_event_subscriptions
                   (id, participant_id, event_name, room_id, task_id, url, secret, refresh_before, cursor, enabled, created, updated)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     secret=excluded.secret,
                     refresh_before=excluded.refresh_before,
                     cursor=excluded.cursor,
                     enabled=1,
                     updated=excluded.updated""",
                (sid, participant["id"], name, room_id, task_id, url, secret, refresh_before, cursor, now, now),
            )
        _log(f"subscribed sub={sid[:12]} event={name} room_id={room_id} task_id={task_id}")
        return {
            "id": sid,
            "refreshBefore": datetime.fromtimestamp(refresh_before, timezone.utc).isoformat(),
        }, None

    def _unsubscribe(self, participant, params):
        if not isinstance(params, dict):
            raise ValueError("Invalid parameters")
        sid = None
        if "id" in params and set(params) == {"id"}:
            if not isinstance(params["id"], str) or not params["id"]:
                raise ValueError("Invalid subscription id")
            sid = params["id"]
        elif {"name", "delivery"}.issubset(params):
            name = params.get("name")
            if name != "workflow.report_ready":
                raise ValueError("Unsupported event name")
            room_id, task_id = self._parse_filter(params.get("arguments"))
            delivery = params.get("delivery")
            if not isinstance(delivery, dict) or delivery.get("mode") != "webhook":
                raise ValueError("Invalid delivery")
            url = validate_webhook_url(delivery.get("url"))
            sid = self._sub_id(participant["id"], name, room_id, task_id, url)
        else:
            raise ValueError("Provide either id or (name, arguments, delivery)")
        with self.lock, self.db:
            self.db.execute(
                "DELETE FROM mcp_event_subscriptions WHERE id=? AND participant_id=?",
                (sid, participant["id"]),
            )
        _log(f"unsubscribed sub={sid[:12]}")
        return {}

    def handle_jsonrpc(self, token, payload):
        with self.lock:
            participant = self.p._by_token(token)
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0" or not isinstance(payload.get("method"), str):
            return {"jsonrpc": "2.0", "id": payload.get("id") if isinstance(payload, dict) else None, "error": {"code": INVALID_REQUEST_CODE, "message": "Invalid JSON-RPC request"}}
        req_id = payload.get("id")
        method = payload["method"]
        params = payload.get("params")
        if params is None:
            params = {}
        try:
            if method in ("server/discover", "initialize"):
                result = {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "serverInfo": {"name": "ai-workflow-chat", "version": "1.0.0"},
                    "capabilities": {"events": {}},
                }
                return {"jsonrpc": "2.0", "id": req_id, "result": result}
            if method == "events/list":
                if not isinstance(params, dict) or params:
                    raise ValueError("events/list takes no parameters")
                return {"jsonrpc": "2.0", "id": req_id, "result": {"events": [REPORT_READY_EVENT]}}
            if method == "events/subscribe":
                result, err = self._subscribe(participant, params)
                if err is not None:
                    return {"jsonrpc": "2.0", "id": req_id, "error": err}
                return {"jsonrpc": "2.0", "id": req_id, "result": result}
            if method == "events/unsubscribe":
                result = self._unsubscribe(participant, params)
                return {"jsonrpc": "2.0", "id": req_id, "result": result}
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": METHOD_NOT_FOUND_CODE, "message": f"Method not found: {method}"}}
        except ValueError as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": INVALID_PARAMS_CODE, "message": str(exc)}}

    def deliver_once(self):
        now = int(time.time())
        mono = time.monotonic()
        with self.lock:
            subs = [
                dict(r)
                for r in self.db.execute(
                    """SELECT s.* FROM mcp_event_subscriptions s
                       JOIN participants p ON p.id = s.participant_id
                       WHERE s.enabled=1 AND s.refresh_before>? AND p.revoked=0 AND p.expires>?""",
                    (now, now),
                ).fetchall()
            ]
        delivered = 0
        for sub in subs:
            sid = sub["id"]
            with self.lock:
                if sub["task_id"] is not None:
                    rows = [
                        dict(r)
                        for r in self.db.execute(
                            """SELECT * FROM workflow_notifications
                               WHERE id>? AND event_name=? AND work_id=?
                               ORDER BY id ASC LIMIT 50""",
                            (sub["cursor"], sub["event_name"], sub["task_id"]),
                        ).fetchall()
                    ]
                else:
                    rows = [
                        dict(r)
                        for r in self.db.execute(
                            """SELECT * FROM workflow_notifications
                               WHERE id>? AND event_name=?
                               ORDER BY id ASC LIMIT 50""",
                            (sub["cursor"], sub["event_name"]),
                        ).fetchall()
                    ]
            for r in rows:
                retry_key = (sid, r["id"])
                retry_info = self._retries.get(retry_key)
                if retry_info and mono < retry_info[1]:
                    break
                event_id = f"workflow-{r['id']}"
                event_payload = {
                    "eventId": event_id,
                    "name": r["event_name"],
                    "timestamp": datetime.fromtimestamp(r["created"], timezone.utc).isoformat(),
                    "data": {
                        "report_id": r["record_id"],
                        "room_id": sub["room_id"],
                        "task_id": r["work_id"],
                        "assignment_id": r["assignment_id"],
                    },
                }
                try:
                    headers, body = sign_standard_webhook(
                        event_id,
                        event_payload,
                        sub["secret"],
                        subscription_id=sid,
                        strict_whsec=True,
                    )
                    status, _ = self.transport(sub["url"], headers, body)
                except Exception as exc:
                    status = 0
                    _log(f"delivery_error event_id={event_id} sub={sid[:12]} error={type(exc).__name__}")
                if 200 <= status < 300:
                    self._retries.pop(retry_key, None)
                    with self.lock, self.db:
                        self.db.execute(
                            "UPDATE mcp_event_subscriptions SET cursor=? WHERE id=? AND cursor<?",
                            (r["id"], sid, r["id"]),
                        )
                    delivered += 1
                    _log(f"delivered event_id={event_id} sub={sid[:12]} http_status={status}")
                else:
                    attempts = (retry_info[0] + 1) if retry_info else 1
                    backoff = min(30.0, float(2 ** min(attempts - 1, 5)))
                    self._retries[retry_key] = (attempts, time.monotonic() + backoff)
                    _log(f"delivery_retry event_id={event_id} sub={sid[:12]} http_status={status} attempt={attempts} backoff_s={backoff:.0f}")
                    break
        return delivered
