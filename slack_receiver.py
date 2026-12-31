#!/usr/bin/env python3
"""Simple Slack Events API receiver: queue @muse mentions for polling.

Loopback only. Stdlib only. Fails closed without SLACK_SIGNING_SECRET.
"""
import hashlib, hmac, json, os, sqlite3, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

DB_PATH = os.environ.get("SLACK_QUEUE_DB", os.path.expanduser("~/.local/state/local-mcp/slack_queue.sqlite"))
PORT = int(os.environ.get("SLACK_RECEIVER_PORT", "8769"))

def verify(secret, timestamp, body, signature, now=None):
    if not secret or not timestamp or not signature:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs((now or time.time()) - ts) > 300:
        return False
    base = b"v0:" + str(ts).encode() + b":" + body
    expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)

class Queue:
    def __init__(self, path):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS slack_queue(
            event_id TEXT PRIMARY KEY, team_id TEXT, channel TEXT, user_id TEXT,
            ts TEXT, thread_ts TEXT, text_sha256 TEXT, text_preview TEXT,
            status TEXT DEFAULT 'pending', received_at INTEGER)""")
        self.db.commit()
    def add(self, row):
        cur = self.db.execute(
            "INSERT OR IGNORE INTO slack_queue VALUES (?,?,?,?,?,?,?,?, 'pending', ?)",
            (*row, int(time.time())))
        self.db.commit()
        return cur.rowcount == 1
    def pending(self, limit=20):
        rows = self.db.execute(
            "SELECT * FROM slack_queue WHERE status='pending' ORDER BY received_at LIMIT ?",
            (max(1, min(limit, 100)),)).fetchall()
        return [dict(r) for r in rows]
    def pending_count(self):
        return self.db.execute(
            "SELECT COUNT(*) FROM slack_queue WHERE status='pending'").fetchone()[0]
    def ack(self, event_id):
        cur = self.db.execute("UPDATE slack_queue SET status='done' WHERE event_id=?", (event_id,))
        self.db.commit()
        return cur.rowcount == 1

def is_mention(event, bot_user_id=""):
    if event.get("bot_id") or event.get("subtype"):
        return False
    if event.get("type") == "app_mention":
        return True
    if event.get("type") == "message":
        text = event.get("text", "")
        return (bot_user_id and f"<@{bot_user_id}>" in text) or "@muse" in text.lower()
    return False

def handle(payload, queue, bot_user_id=""):
    """Return (status, body_dict_or_str). Signature checked by caller."""
    if payload.get("type") == "url_verification":
        return 200, {"challenge": payload.get("challenge", "")}
    event = payload.get("event") or {}
    if payload.get("type") != "event_callback" or not is_mention(event, bot_user_id):
        return 200, {"ok": True, "ignored": True}
    text = event.get("text", "")
    row = (payload.get("event_id", ""), payload.get("team_id", ""),
           event.get("channel", ""), event.get("user", ""), event.get("ts", ""),
           event.get("thread_ts", ""), hashlib.sha256(text.encode()).hexdigest(),
           text[:200])
    if not row[0]:
        return 400, {"ok": False, "error": "missing event_id"}
    added = queue.add(row)
    return 200, {"ok": True, "queued": added, "duplicate": not added}

QUEUE = None

def pending_status(queue):
    return {"pending": queue.pending_count()}

def log_status(method, path, status, payload_type="", sig_present=False):
    print(f"slack_receiver {method} {path} status={status} type={payload_type or '-'} sig={'present' if sig_present else 'absent'}", file=sys.stderr, flush=True)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def _send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/healthz":
            self._send(200, {"ok": True, "configured": bool(os.environ.get("SLACK_SIGNING_SECRET"))})
        elif url.path == "/webhooks/slack/status":
            self._send(200, pending_status(QUEUE))
        elif url.path == "/queue":
            limit = int(parse_qs(url.query).get("limit", ["20"])[0])
            self._send(200, {"ok": True, "events": QUEUE.pending(limit)})
        else:
            self._send(404, {"ok": False})
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/queue/ack":
            try:
                event_id = json.loads(body or b"{}").get("event_id", "")
            except ValueError:
                event_id = ""
            self._send(200, {"ok": QUEUE.ack(event_id)})
            return
        if self.path != "/webhooks/slack":
            self._send(404, {"ok": False})
            return
        sig_present = bool(self.headers.get("X-Slack-Signature"))
        try:
            payload_type = json.loads(body).get("type", "") if body else ""
        except Exception:
            payload_type = ""
        secret = os.environ.get("SLACK_SIGNING_SECRET", "")
        if not secret:
            log_status("POST", self.path, 503, payload_type, sig_present)
            self._send(503, {"ok": False, "error": "not configured"})
            return
        if not verify(secret, self.headers.get("X-Slack-Request-Timestamp", ""),
                      body, self.headers.get("X-Slack-Signature", "")):
            log_status("POST", self.path, 401, payload_type, sig_present)
            self._send(401, {"ok": False, "error": "bad signature"})
            return
        try:
            payload = json.loads(body)
        except ValueError:
            log_status("POST", self.path, 400, payload_type, sig_present)
            self._send(400, {"ok": False, "error": "bad json"})
            return
        status, result = handle(payload, QUEUE, os.environ.get("SLACK_BOT_USER_ID", ""))
        log_status("POST", self.path, status, payload_type, sig_present)
        self._send(status, result)

def main():
    global QUEUE
    QUEUE = Queue(DB_PATH)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()

if __name__ == "__main__":
    main()
