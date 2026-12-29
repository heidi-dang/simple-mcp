// Standalone data-only D1 adapter; membership and cookie verification belong
// to the trusted caller. A repo ID or a message does not confer permissions.
// Keep the original write/primary binding so retry lookups follow commits.
const MAX_MESSAGES = 10_000;
const MAX_PAGE = 100;
const MAX_PENDING = 100;
const MAX_ACTIVE = 100;
const STATE_TTL = 300_000;
const SESSION_TTL = 86_400_000;
const DIGEST = /^[0-9a-f]{64}$/;
const LOGIN = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$/;
const textEncoder = new TextEncoder();

function safeInteger(value, minimum, maximum=Number.MAX_SAFE_INTEGER) {
  if (!Number.isSafeInteger(value) || value < minimum || value > maximum) {
    throw new TypeError("Invalid bounded integer");
  }
  return value;
}

function boundedText(value, max, key=false) {
  if (typeof value !== "string" || !value.trim() || value.length > max
      || value.includes("\u0000") || /[\uD800-\uDFFF]/u.test(value)
      || (key && value !== value.trim()) || textEncoder.encode(value).length > max) {
    throw new TypeError("Invalid bounded text");
  }
  return value;
}

export function validRoomBody(value) {
  try { boundedText(value,16_384); } catch { return false; }
  return !/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(value);
}

function login(value) {
  if (typeof value !== "string" || value.length > 39 || value !== value.trim() || !LOGIN.test(value)) {
    throw new TypeError("Invalid member login");
  }
  return value;
}

function validDigest(value) {
  return typeof value === "string" && value.length === 64 && DIGEST.test(value);
}

function checkedLifetime(hash, expiresMs, nowMs, maximum) {
  if (!validDigest(hash)) throw new TypeError("Invalid digest");
  safeInteger(nowMs, 0);
  safeInteger(expiresMs, 1);
  if (expiresMs <= nowMs || expiresMs-nowMs > maximum) {
    throw new RangeError("Invalid bounded expiry");
  }
}

function message(row, repoId) {
  if (!row || row.repo_id !== repoId) throw new Error("Unexpected room record");
  return {
    id: safeInteger(row.id, 1),
    repo_id: repoId,
    author_id: safeInteger(row.author_id, 1),
    author_name: login(row.author_name),
    body: validRoomBody(row.body) ? row.body : (()=>{throw new TypeError("Invalid room text");})(),
    created_at: safeInteger(row.created_at, 0),
    request_id: boundedText(row.request_id, 128, true),
  };
}

function assertRun(result) {
  if (!result || result.success !== true) throw new Error("Room store write failed");
}

// Table/column identifiers are fixed constants, never caller input.
const STATE_PRUNE = "DELETE FROM oauth_states WHERE state_hash IN (SELECT state_hash FROM oauth_states WHERE expires_ms<=? ORDER BY expires_ms,state_hash LIMIT ?)";
const SESSION_PRUNE = "DELETE FROM active_sessions WHERE session_hash IN (SELECT session_hash FROM active_sessions WHERE expires_ms<=? ORDER BY expires_ms,session_hash LIMIT ?)";

export class RoomStore {
  #db;
  constructor(db) {
    if (!db || typeof db.prepare !== "function") throw new TypeError("D1 binding required");
    this.#db = db;
  }

  async readMessages(repoId, after=0, limit=50) {
    safeInteger(repoId, 1);
    safeInteger(after, 0);
    safeInteger(limit, 1, MAX_PAGE);
    const response = await this.#db.prepare(
      "SELECT id,repo_id,author_id,author_name,body,created_at,request_id FROM room_messages WHERE repo_id=? AND id>? ORDER BY id ASC LIMIT ?"
    ).bind(repoId, after, limit).all();
    if (!response || response.success !== true || !Array.isArray(response.results)
        || response.results.length > limit) {
      throw new Error("Unexpected room page");
    }
    const rows = response.results.map(row => message(row, repoId));
    let previous = after;
    for (const row of rows) {
      if (row.id <= previous) throw new Error("Unexpected room cursor");
      previous = row.id;
    }
    return rows;
  }

  async readLatestCursor(repoId) {
    safeInteger(repoId,1);
    const row=await this.#db.prepare(
      "SELECT repo_id,id FROM room_messages WHERE repo_id=? ORDER BY id DESC LIMIT 1"
    ).bind(repoId).first();
    if(row==null)return 0;
    if(row.repo_id!==repoId)throw new Error("Unexpected room cursor");
    return safeInteger(row.id,1);
  }

  async readLatestMessages(repoId, limit=50) {
    safeInteger(repoId, 1);
    safeInteger(limit, 1, MAX_PAGE);
    // Select only the bounded tail through the existing repository/ID index.
    // Validate the database's descending order before reversing for display.
    const response = await this.#db.prepare(
      "SELECT id,repo_id,author_id,author_name,body,created_at,request_id FROM room_messages WHERE repo_id=? ORDER BY id DESC LIMIT ?"
    ).bind(repoId, limit).all();
    if (!response || response.success !== true || !Array.isArray(response.results)
        || response.results.length > limit) {
      throw new Error("Unexpected room page");
    }
    const rows = response.results.map(row => message(row, repoId));
    let previous;
    for (const row of rows) {
      if (previous !== undefined && row.id >= previous) throw new Error("Unexpected room order");
      previous = row.id;
    }
    return rows.reverse();
  }

  async appendMessage(repoId, member, body, requestId, nowMs) {
    safeInteger(repoId, 1);
    if (!member || typeof member !== "object" || Array.isArray(member)) {
      throw new TypeError("Member required");
    }
    const author = safeInteger(member.id, 1);
    const name = login(member.login);
    if (!validRoomBody(body)) throw new TypeError("Invalid room text");
    requestId = boundedText(requestId, 128, true);
    safeInteger(nowMs, 0);
    // The count and insert are one SQL statement, not a read-then-write race.
    // Exact retries also work at capacity by looking up the existing key.
    const inserted = await this.#db.prepare(
      "INSERT INTO room_messages(repo_id,author_id,author_name,body,created_at,request_id) " +
      "SELECT ?,?,?,?,?,? WHERE (SELECT count(*) FROM room_messages WHERE repo_id=?)<? " +
      "ON CONFLICT(repo_id,author_id,request_id) DO NOTHING " +
      "RETURNING id,repo_id,author_id,author_name,body,created_at,request_id"
    ).bind(repoId, author, name, body, nowMs, requestId, repoId, MAX_MESSAGES).first();
    const row = inserted ?? await this.#db.prepare(
      "SELECT id,repo_id,author_id,author_name,body,created_at,request_id FROM room_messages WHERE repo_id=? AND author_id=? AND request_id=?"
    ).bind(repoId, author, requestId).first();
    if (row == null) throw new RangeError("Room message capacity reached");
    const result = message(row, repoId);
    if (result.author_id !== author || result.request_id !== requestId || result.body !== body) {
      throw new Error("Conflicting message request");
    }
    return result;
  }

  async beginState(stateHash, expiresMs, nowMs) {
    checkedLifetime(stateHash, expiresMs, nowMs, STATE_TTL);
    assertRun(await this.#db.prepare(STATE_PRUNE).bind(nowMs, MAX_PENDING).run());
    const row = await this.#db.prepare(
      "INSERT INTO oauth_states(state_hash,expires_ms) SELECT ?,? WHERE (SELECT count(*) FROM oauth_states)<? " +
      "ON CONFLICT(state_hash) DO NOTHING RETURNING state_hash"
    ).bind(stateHash, expiresMs, MAX_PENDING).first();
    return row?.state_hash === stateHash;
  }

  async consumeState(stateHash, nowMs) {
    if (!validDigest(stateHash)) return false;
    safeInteger(nowMs, 0);
    // Delete and take the expiry in the same statement; concurrent attempts
    // cannot both consume it. Even an expired matched state is removed.
    const row = await this.#db.prepare(
      "DELETE FROM oauth_states WHERE state_hash=? RETURNING expires_ms"
    ).bind(stateHash).first();
    return row != null && safeInteger(row.expires_ms, 1) > nowMs;
  }

  async beginSession(sessionHash, expiresMs, nowMs) {
    checkedLifetime(sessionHash, expiresMs, nowMs, SESSION_TTL);
    assertRun(await this.#db.prepare(SESSION_PRUNE).bind(nowMs, MAX_ACTIVE).run());
    const row = await this.#db.prepare(
      "INSERT INTO active_sessions(session_hash,expires_ms) SELECT ?,? WHERE (SELECT count(*) FROM active_sessions)<? " +
      "ON CONFLICT(session_hash) DO NOTHING RETURNING session_hash"
    ).bind(sessionHash, expiresMs, MAX_ACTIVE).first();
    return row?.session_hash === sessionHash;
  }

  async activeSession(sessionHash, nowMs) {
    if (!validDigest(sessionHash)) return false;
    safeInteger(nowMs, 0);
    const row = await this.#db.prepare(
      "SELECT expires_ms FROM active_sessions WHERE session_hash=?"
    ).bind(sessionHash).first();
    if (row == null) return false;
    if (safeInteger(row.expires_ms, 1) > nowMs) return true;
    // Once observed expired, never leave that matching digest available for a
    // later regressed clock. The conditional delete cannot remove a new expiry.
    assertRun(await this.#db.prepare(
      "DELETE FROM active_sessions WHERE session_hash=? AND expires_ms<=?"
    ).bind(sessionHash, nowMs).run());
    return false;
  }

  async revokeSession(sessionHash) {
    if (!validDigest(sessionHash)) return;
    assertRun(await this.#db.prepare(
      "DELETE FROM active_sessions WHERE session_hash=?"
    ).bind(sessionHash).run());
  }
}
