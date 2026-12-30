"""Standalone workflow DB fixture for simple-mcp tests.

Builds a disposable SQLite database from scratch. It never opens or copies the
live workflow.sqlite, so test results do not depend on live assignment state,
message history, participant grants, or webhook deliveries.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from pathlib import Path

FIXTURE_ASSIGNMENT_ID = 2
FIXTURE_STATUS = "reported"

_SCHEMA = """
CREATE TABLE messages(id INTEGER PRIMARY KEY, author TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, created INTEGER NOT NULL);
CREATE TABLE states(key TEXT PRIMARY KEY, expires INTEGER NOT NULL);
CREATE TABLE sessions(key TEXT PRIMARY KEY, expires INTEGER NOT NULL);
CREATE TABLE participants(id INTEGER PRIMARY KEY,label TEXT UNIQUE NOT NULL,token_hash TEXT UNIQUE NOT NULL,expires INTEGER NOT NULL,revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE shared_messages(id INTEGER PRIMARY KEY,participant_id INTEGER NOT NULL,message_id INTEGER NOT NULL,UNIQUE(participant_id,message_id));
CREATE TABLE participant_drafts(participant_id INTEGER NOT NULL,request_id TEXT NOT NULL,message_id INTEGER NOT NULL,PRIMARY KEY(participant_id,request_id));
CREATE TABLE participant_roles(participant_id INTEGER PRIMARY KEY,role TEXT NOT NULL);
CREATE TABLE delegations(id INTEGER PRIMARY KEY,chief INTEGER NOT NULL,assignee INTEGER NOT NULL,role TEXT NOT NULL,task TEXT NOT NULL,request_id TEXT NOT NULL,status TEXT NOT NULL,created INTEGER NOT NULL,UNIQUE(chief,request_id));
CREATE TABLE work_requests(id INTEGER PRIMARY KEY,chief INTEGER NOT NULL,message_id INTEGER NOT NULL,created INTEGER NOT NULL);
CREATE TABLE work_assignments(id INTEGER PRIMARY KEY,work_id INTEGER NOT NULL,assignee INTEGER NOT NULL,request_id TEXT NOT NULL,task TEXT NOT NULL,status TEXT NOT NULL,created INTEGER NOT NULL,UNIQUE(work_id,request_id));
CREATE TABLE work_reports(id INTEGER PRIMARY KEY,assignment_id INTEGER NOT NULL,request_id TEXT NOT NULL,text TEXT NOT NULL,created INTEGER NOT NULL,UNIQUE(assignment_id,request_id));
CREATE TABLE work_questions(id INTEGER PRIMARY KEY,assignment_id INTEGER NOT NULL,request_id TEXT NOT NULL,text TEXT NOT NULL,created INTEGER NOT NULL,UNIQUE(assignment_id,request_id));
CREATE TABLE workflow_notifications(id INTEGER PRIMARY KEY,event_name TEXT NOT NULL,work_id INTEGER NOT NULL,assignment_id INTEGER NOT NULL,record_id INTEGER NOT NULL,created INTEGER NOT NULL,UNIQUE(event_name,record_id));
CREATE TABLE outbound_webhook_deliveries(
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
CREATE TABLE muse_webhook_receipts(
    id INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    task_id INTEGER,
    round INTEGER,
    created INTEGER NOT NULL
);
"""


def _digest(label: str) -> str:
    return hashlib.sha256(f"fixture-{label}-token".encode()).hexdigest()


def build_fixture(dst: Path) -> None:
    dst = Path(dst)
    if dst.exists():
        dst.unlink()
    now = int(time.time())
    expires = now + 10 * 365 * 86400
    db = sqlite3.connect(dst)
    try:
        db.executescript(_SCHEMA)
        db.executemany(
            "INSERT INTO participants(id,label,token_hash,expires,revoked) VALUES(?,?,?,?,0)",
            [(1, "Dot", _digest("Dot"), expires), (2, "grok", _digest("grok"), expires), (3, "muse", _digest("muse"), expires)],
        )
        db.executemany(
            "INSERT INTO participant_roles(participant_id,role) VALUES(?,?)",
            [(1, "chief_developer"), (2, "developer"), (3, "developer")],
        )
        messages = [
            (1, "You", "task", "Fixture owner request"),
            (2, "AI · Dot", "message", "Assignment #1 · grok (developer)\nFixture assignment one"),
            (15, "You", "task", "MCP fixture upgrade assignment"),
            (16, "AI · Dot", "message", "Assignment #2 · grok (developer)\nMCP fixture upgrade assignment"),
            (34, "AI · Dot", "message", "Review of assignment #2 · needs changes\nHanding off Task 5 to @muse after Grok's handoff."),
            (35, "AI · Dot", "message", "Reply on assignment #2\n@muse [Task 5 Handoff]: verify the auth files, run the full suite, and report back."),
            (41, "AI · Dot", "message", "@muse Please create a new assignment for the isolated test fixture cleanup. Reply with the new assignment ID and scope before starting implementation."),
        ]
        db.executemany(
            "INSERT INTO messages(id,author,kind,text,created) VALUES(?,?,?,?,?)",
            [(i, author, kind, text, now) for i, author, kind, text in messages],
        )
        db.executemany(
            "INSERT INTO work_requests(id,chief,message_id,created) VALUES(?,1,?,?)",
            [(1, 1, now), (2, 15, now)],
        )
        db.executemany(
            "INSERT INTO work_assignments(id,work_id,assignee,request_id,task,status,created) VALUES(?,?,?,?,?,?,?)",
            [
                (1, 1, 2, "fixture-assignment-1", "Fixture assignment one", "reported", now),
                (2, 2, 2, "fixture-assignment-2", "MCP fixture upgrade assignment", FIXTURE_STATUS, now),
            ],
        )
        db.executemany(
            "INSERT INTO shared_messages(participant_id,message_id) VALUES(?,?)",
            [(1, 1), (2, 2), (1, 15), (2, 16), (3, 35), (3, 41)],
        )
        db.commit()
    finally:
        db.close()


def fixture_backup(src: Path, dst: Path) -> None:
    """Compatibility wrapper: src is ignored; the fixture is standalone."""
    del src
    build_fixture(dst)
