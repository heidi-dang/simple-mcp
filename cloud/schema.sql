-- Standalone room data only. No credentials, tokens, host access or dispatch.
-- The adapter enforces bounded insertion atomically in each INSERT statement.
CREATE TABLE IF NOT EXISTS room_messages (
    id INTEGER PRIMARY KEY CHECK(id BETWEEN 1 AND 9007199254740991),
    repo_id INTEGER NOT NULL CHECK(typeof(repo_id)='integer' AND repo_id BETWEEN 1 AND 9007199254740991),
    author_id INTEGER NOT NULL CHECK(typeof(author_id)='integer' AND author_id BETWEEN 1 AND 9007199254740991),
    author_name TEXT NOT NULL CHECK(length(author_name) BETWEEN 1 AND 39),
    body TEXT NOT NULL CHECK(length(CAST(body AS BLOB)) BETWEEN 1 AND 16384 AND instr(body,char(0))=0),
    created_at INTEGER NOT NULL CHECK(typeof(created_at)='integer' AND created_at BETWEEN 0 AND 9007199254740991),
    request_id TEXT NOT NULL CHECK(length(CAST(request_id AS BLOB)) BETWEEN 1 AND 128 AND instr(request_id,char(0))=0),
    UNIQUE(repo_id, author_id, request_id)
);

CREATE INDEX IF NOT EXISTS room_messages_repo_cursor ON room_messages(repo_id, id);

CREATE TABLE IF NOT EXISTS oauth_states (
    state_hash TEXT PRIMARY KEY NOT NULL
        CHECK(length(state_hash)=64 AND state_hash NOT GLOB '*[^0-9a-f]*'),
    expires_ms INTEGER NOT NULL
        CHECK(typeof(expires_ms)='integer' AND expires_ms BETWEEN 1 AND 9007199254740991)
);

CREATE INDEX IF NOT EXISTS oauth_states_expiry ON oauth_states(expires_ms, state_hash);

CREATE TABLE IF NOT EXISTS active_sessions (
    session_hash TEXT PRIMARY KEY NOT NULL
        CHECK(length(session_hash)=64 AND session_hash NOT GLOB '*[^0-9a-f]*'),
    expires_ms INTEGER NOT NULL
        CHECK(typeof(expires_ms)='integer' AND expires_ms BETWEEN 1 AND 9007199254740991)
);

CREATE INDEX IF NOT EXISTS active_sessions_expiry ON active_sessions(expires_ms, session_hash);
