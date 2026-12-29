// Standalone Worker contract tests. All tokens, identities and provider
// responses are invented fixtures; no listeners or network calls are used.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import worker, { createHandler } from "./worker.mjs";

const origin = "https://rooms.fixture.invalid";
const env = {
  ORIGIN: origin,
  GITHUB_CLIENT_ID: "fixture-client-id",
  GITHUB_CLIENT_SECRET: "fixture-client-secret-not-real",
  REPO_ID: "1001",
  OWNER_ID: "101",
  OWNER_LOGIN: "fixture-owner",
  REPO_NAME: "fictional-room",
  SESSION_KEY: Buffer.alloc(32, 9).toString("base64url"),
};
const TOKEN_A = "invented-provider-token-a";
const TOKEN_B = "invented-provider-token-b";
const MEMBER_A = { id: 101, login: "fixture-owner", role: "admin" };
const MEMBER_B = { id: 202, login: "fixture-participant", role: "write" };

function opaque(index) {
  const bytes = Buffer.alloc(32, 77);
  bytes.writeUInt32BE(index, 0);
  return bytes.toString("base64url");
}
function digest(value) {
  return createHash("sha256").update(value).digest("hex");
}
function fixture() {
  const states = new Map();
  const sessions = new Map();
  const loginCookies = new Map();
  const sealedCookies = new Map();
  const members = new Map([[TOKEN_A, MEMBER_A], [TOKEN_B, MEMBER_B]]);
  const messages = [];
  const calls = { exchange: [], verify: [], read: [], append: [] };
  let tokenIndex = 0;

  const store = {
    async beginState(hash, expiry, now) {
      if (states.has(hash) || expiry <= now) return false;
      states.set(hash, expiry);
      return true;
    },
    async consumeState(hash, now) {
      const expiry = states.get(hash);
      if (expiry === undefined || now >= expiry) return false;
      states.delete(hash);
      return true;
    },
    async beginSession(hash, expiry, now) {
      if (sessions.has(hash) || expiry <= now) return false;
      sessions.set(hash, expiry);
      return true;
    },
    async activeSession(hash, now) {
      return sessions.has(hash) && sessions.get(hash) > now;
    },
    async revokeSession(hash) {
      sessions.delete(hash);
    },
    async readMessages(repoId, after, limit) {
      calls.read.push({ repoId, after, limit });
      return messages.filter(row => String(row.repo_id) === String(repoId) && row.id > after)
        .slice(0, limit);
    },
    async appendMessage(repoId, member, body, requestId, nowMs) {
      calls.append.push({ repoId, member, body, requestId, nowMs });
      const prior = messages.find(row => String(row.repo_id) === String(repoId)
        && row.author_id === member.id && row.request_id === requestId);
      if (prior) {
        if (prior.body !== body) throw new Error("Conflicting exact fixture request ID");
        return prior;
      }
      const row = { id: messages.length + 1, repo_id: Number(repoId),
        author_id: member.id, author_name: member.login, body,
        created_at: nowMs, request_id: requestId };
      messages.push(row);
      return row;
    },
  };
  const auth = {
    async exchangeCode(config, code, verifier) {
      calls.exchange.push({ config, code, verifier });
      if (code === "fixture-code-a") return TOKEN_A;
      if (code === "fixture-code-b") return TOKEN_B;
      return null;
    },
    async verifyMember(config, token) {
      calls.verify.push({ config, token });
      return members.get(token) || null;
    },
  };
  const session = {
    randomToken() { return opaque(++tokenIndex); },
    async beginLogin(key, nowMs) {
      const state = opaque(++tokenIndex);
      const verifier = opaque(++tokenIndex);
      const challenge = createHash("sha256").update(verifier).digest("base64url");
      const cookie = opaque(++tokenIndex);
      const stateHash = digest(state);
      loginCookies.set(cookie, { state, verifier, stateHash });
      return { state, challenge, cookie, stateHash };
    },
    async readLoginState(...args) {
      const row = args.map(arg => loginCookies.get(arg)).find(Boolean);
      if (!row || !args.includes(row.state)) return null;
      return { verifier: row.verifier, stateHash: row.stateHash };
    },
    async issueSession(key, data, nowMs) {
      const cookie = opaque(++tokenIndex);
      sealedCookies.set(cookie, { ...data });
      return cookie;
    },
    async openSession(...args) {
      const row = args.map(arg => sealedCookies.get(arg)).find(Boolean);
      return row ? { ...row } : null;
    },
  };

  const handler = createHandler({ store, auth, session });
  async function get(path, cookie = "", site = origin) {
    return handler(new Request(site + path, { headers: cookie ? { Cookie: cookie } : {} }), env);
  }
  async function post(path, cookie, fields, source = origin) {
    const body = new URLSearchParams(fields).toString();
    return handler(new Request(origin + path, { method: "POST", headers: {
      Cookie: cookie, Origin: source, "Content-Type": "application/x-www-form-urlencoded",
    }, body }), env);
  }

  return { store, auth, session, members, messages, calls, states, sessions, loginCookies,
    sealedCookies, get, post };
}
function cookiePair(response, name) {
  const entry = response.headers.getSetCookie().find(raw => raw.startsWith(name + "="));
  assert.ok(entry, "expected fixture cookie");
  return entry.split(";")[0];
}
function isDenied(response) {
  assert.ok(response.status >= 400 && response.status < 500,
    "request must be denied with a client error");
}
async function begin(f) {
  const response = await f.get("/auth/github/start");
  assert.ok(response.status >= 300 && response.status < 400);
  const redirect = new URL(response.headers.get("location"));
  assert.equal(redirect.origin, "https://github.com");
  assert.equal(redirect.pathname, "/login/oauth/authorize");
  assert.ok(redirect.searchParams.get("state"));
  assert.ok(redirect.searchParams.get("code_challenge"));
  assert.equal(redirect.searchParams.get("code_challenge_method"), "S256");
  assert.equal(redirect.searchParams.get("client_id"), env.GITHUB_CLIENT_ID);
  assert.ok(!redirect.href.includes(env.GITHUB_CLIENT_SECRET));
  return { state: redirect.searchParams.get("state"),
    cookie: cookiePair(response, "rooms_login") };
}
async function finish(f, login, code) {
  return f.get("/auth/github/callback?" + new URLSearchParams({
    code, state: login.state,
  }), login.cookie);
}
async function login(f, code) {
  const beginRecord = await begin(f);
  const response = await finish(f, beginRecord, code);
  assert.ok(response.status >= 300 && response.status < 400);
  const cookie = cookiePair(response, "rooms_session");
  const sealed = cookie.split("=")[1];
  assert.ok(!cookie.includes(TOKEN_A) && !cookie.includes(TOKEN_B));
  const text = await response.text();
  assert.ok(!text.includes(TOKEN_A) && !text.includes(TOKEN_B));
  assert.ok(f.sessions.has(digest(sealed)));
  assert.equal(f.sessions.has(sealed), false);
  return { cookie, csrf: f.sealedCookies.get(sealed).csrf };
}

test("standalone worker export and one-use browser-bound login flow", async () => {
  assert.equal(typeof worker.fetch, "function");
  const f = fixture();
  const root = await f.get("/");
  assert.ok(root.status === 200 || (root.status >= 300 && root.status < 400));
  assert.equal(f.calls.read.length, 0);
  const first = await begin(f);
  const missingCookie = await f.get("/auth/github/callback?" + new URLSearchParams({
    state: first.state, code: "fixture-code-a",
  }));
  isDenied(missingCookie);
  assert.equal(f.calls.exchange.length, 0);
  const changedState = await f.get("/auth/github/callback?" + new URLSearchParams({
    state: opaque(9999), code: "fixture-code-a",
  }), first.cookie);
  isDenied(changedState);
  assert.equal(f.calls.exchange.length, 0);

  // A separately initiated legitimate flow verifies the exact provider grant.
  const active = await begin(f);
  const completed = await finish(f, active, "fixture-code-a");
  assert.ok(completed.status >= 300 && completed.status < 400);
  const cookie = cookiePair(completed, "rooms_session");
  assert.ok(!cookie.includes(TOKEN_A));
  assert.equal(f.calls.exchange.length, 1);
  assert.equal(f.calls.verify.at(-1).token, TOKEN_A);
  const replay = await finish(f, active, "fixture-code-a");
  isDenied(replay);
  assert.equal(f.calls.exchange.length, 1);
  assert.equal(f.sessions.size, 1);
});

test("room reads and writes recheck membership; two approved chat identities share plain text", async () => {
  const f = fixture();
  const alice = await login(f, "fixture-code-a");
  const bob = await login(f, "fixture-code-b");
  const beforeRead = f.calls.verify.length;
  const initial = await f.get("/room", alice.cookie);
  assert.equal(initial.status, 200);
  assert.ok(f.calls.verify.length > beforeRead);
  const initialHtml = await initial.text();
  assert.ok(initialHtml.includes("request_id") && initialHtml.includes("csrf"));
  assert.ok(!initialHtml.includes(TOKEN_A) && !initialHtml.includes(env.GITHUB_CLIENT_SECRET));

  const beforeWrite = f.calls.verify.length;
  const sent = await f.post("/room/post", alice.cookie, {
    body: "hello <b>fixture</b>", csrf: alice.csrf, request_id: opaque(1001),
  });
  assert.equal(sent.status, 303);
  assert.ok(sent.headers.get("location").startsWith("/room"));
  assert.ok(f.calls.verify.length > beforeWrite);
  const replied = await f.post("/room/post", bob.cookie, {
    body: "fixture reply", csrf: bob.csrf, request_id: opaque(1002),
  });
  assert.equal(replied.status, 303);
  assert.deepEqual(f.messages.map(row => [row.author_id, row.body]),
    [[MEMBER_A.id, "hello <b>fixture</b>"], [MEMBER_B.id, "fixture reply"]]);

  const duplicate = await f.post("/room/post", alice.cookie, {
    body: "hello <b>fixture</b>", csrf: alice.csrf, request_id: opaque(1001),
  });
  assert.equal(duplicate.status, 303);
  assert.equal(f.messages.length, 2);
  for (const current of [alice, bob]) {
    const response = await f.get("/room", current.cookie);
    assert.equal(response.status, 200);
    const html = await response.text();
    assert.ok(html.includes("hello &lt;b&gt;fixture&lt;/b&gt;"));
    assert.ok(!html.includes("hello <b>fixture</b>"));
    assert.ok(html.includes("fixture reply"));
    assert.ok(html.includes(MEMBER_A.login) && html.includes(MEMBER_B.login));
    assert.ok(!html.includes(TOKEN_A) && !html.includes(TOKEN_B));
  }
});

test("ordinary denied requests have no message effects and no transcript", async () => {
  const f = fixture();
  // A user lacking the configured repository grant is denied at login.
  f.members.delete(TOKEN_B);
  const deniedLogin = await finish(f, await begin(f), "fixture-code-b");
  isDenied(deniedLogin);
  assert.equal(f.sessions.size, 0);
  const alice = await login(f, "fixture-code-a");
  const valid = { body: "fixture text", csrf: alice.csrf, request_id: opaque(1003) };

  const missing = await f.get("/room");
  // A login redirect is also a denial if no transcript is disclosed.
  assert.ok(missing.status >= 300);
  assert.equal(f.calls.read.length, 0);
  isDenied(await f.post("/room/post", alice.cookie, valid, "https://other.fixture.invalid"));
  isDenied(await f.post("/room/post", alice.cookie, { ...valid, csrf: "wrong-fixture-csrf" }));
  for (const field of ["author_id", "user_id", "repo_id", "login"]) {
    isDenied(await f.post("/room/post", alice.cookie, { ...valid, [field]: "202" }));
  }
  isDenied(await f.get("/room", alice.cookie, "https://other.fixture.invalid"));
  assert.equal(f.messages.length, 0);

  // A current identity mismatch must not use the old session.
  f.members.set(TOKEN_A, { ...MEMBER_A, id: MEMBER_B.id });
  isDenied(await f.get("/room", alice.cookie));
  isDenied(await f.post("/room/post", alice.cookie, valid));
  // Use a fresh authorized session before checking independent current-role denial.
  f.members.set(TOKEN_A, MEMBER_A);
  const renewed = await login(f, "fixture-code-a");
  f.members.set(TOKEN_A, { ...MEMBER_A, login: "other-fixture-login" });
  isDenied(await f.get("/room", renewed.cookie));
  isDenied(await f.post("/room/post", renewed.cookie, { ...valid, csrf: renewed.csrf }));
  f.members.set(TOKEN_A, MEMBER_A);
  const revoked = await login(f, "fixture-code-a");
  // An already-open session loses access when its current role is revoked.
  f.members.delete(TOKEN_A);
  isDenied(await f.get("/room", revoked.cookie));
  isDenied(await f.post("/room/post", revoked.cookie, { ...valid, csrf: revoked.csrf }));
  assert.equal(f.messages.length, 0);
  assert.ok(f.calls.verify.length > 1);
});

test("accepted message text remains displayable and control text is denied before persistence", async () => {
  const f = fixture();
  const alice = await login(f, "fixture-code-a");
  for (const body of ["bad\u0001text", "bad\u000btext", "bad\u007ftext"]) {
    isDenied(await f.post("/room/post", alice.cookie, {body,csrf:alice.csrf,request_id:opaque(2000)}));
  }
  assert.equal(f.messages.length,0);
  assert.equal((await f.post("/room/post", alice.cookie, {body:"line one\nline two\tUnicode café",csrf:alice.csrf,request_id:opaque(2001)})).status,303);
  const result=await f.get("/room",alice.cookie);
  assert.equal(result.status,200);
  const html=await result.text();
  assert.ok(html.includes("Unicode café"));
  assert.ok(html.includes("Page limit: 50"));
});

test("logout revokes server-side session; chat routes do not expose unrelated operations", async () => {
  const f = fixture();
  const current = await login(f, "fixture-code-a");
  const wrong = await f.post("/auth/logout", current.cookie, { csrf: "wrong-fixture-csrf" });
  isDenied(wrong);
  assert.equal((await f.get("/room", current.cookie)).status, 200);
  const loggedOut = await f.post("/auth/logout", current.cookie, { csrf: current.csrf });
  assert.ok(loggedOut.status >= 200 && loggedOut.status < 400);
  assert.equal(f.sessions.size, 0);
  const replayRead = await f.get("/room", current.cookie);
  assert.ok(replayRead.status >= 300);
  isDenied(await f.post("/room/post", current.cookie, {
    body: "not accepted", csrf: current.csrf, request_id: opaque(1004),
  }));

  for (const path of ["/register", "/tools", "/tasks", "/terminal", "/agent/run"]) {
    const response = await f.get(path);
    assert.equal(response.status, 404);
  }
  assert.equal(f.messages.length, 0);
});
