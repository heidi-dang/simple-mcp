import assert from "node:assert/strict";
import test from "node:test";
import { exchangeCode, verifyMember } from "./github_auth.mjs";

const TOKEN = "fixture-user-token";
const CODE = "fixture-code";
const VERIFIER = "v".repeat(43);
const SECRET = "fixture-client-secret";
const API = "https://api.github.com";
const TOKEN_URL = "https://github.com/login/oauth/access_token";

function config(changes = {}) {
  return {
    clientId: "fixture-client", clientSecret: SECRET, origin: "https://rooms.example.test",
    repoId: 73, ownerId: 99, ownerLogin: "fixture-owner", repoName: "fixture-repo",
    ...changes,
  };
}

function user(changes = {}) {
  return { id: 41, login: "fixture-person", type: "User", ...changes };
}

function repo(changes = {}) {
  return {
    id: 73, name: "fixture-repo", owner: { id: 99, login: "fixture-owner" },
    archived: false, disabled: false, ...changes,
  };
}

function permission(changes = {}) {
  return { permission: "write", role_name: "maintain", user: user(), ...changes };
}

function json(value, status = 200) {
  return new Response(JSON.stringify(value), {
    status, headers: { "content-type": "application/json; charset=utf-8" },
  });
}

function transport(responses) {
  const calls = [];
  const fetcher = async (url, options) => {
    calls.push({ url, options });
    assert.ok(responses.length > 0, "unexpected fixture request");
    const result = responses.shift();
    if (result instanceof Error) throw result;
    return result;
  };
  return { calls, fetcher };
}

test("code exchange uses fixed HTTPS callback and S256 verifier contract", async () => {
  const t = transport([json({ access_token: TOKEN, token_type: "bearer", expires_in: 3600,
                              refresh_token: "ignored-fixture-value" })]);
  assert.equal(await exchangeCode(config(), CODE, VERIFIER, t.fetcher), TOKEN);
  assert.equal(t.calls.length, 1);
  const { url, options } = t.calls[0];
  assert.equal(url, TOKEN_URL);
  assert.equal(options.method, "POST");
  assert.equal(options.redirect, "error");
  assert.ok(options.signal instanceof AbortSignal);
  assert.equal(new Headers(options.headers).get("accept"), "application/json");
  assert.equal(new Headers(options.headers).get("authorization"), null);
  assert.deepEqual(Object.fromEntries(new URLSearchParams(options.body)), {
    client_id: "fixture-client", client_secret: SECRET, code: CODE,
    redirect_uri: "https://rooms.example.test/auth/github/callback", code_verifier: VERIFIER,
  });
});

test("current member identity and role are derived from separate fixed API responses", async () => {
  for (const [legacy, role] of [["admin", "admin"], ["write", "write"], ["write", "maintain"]]) {
    const t = transport([json(user()), json(repo()),
      json(permission({ permission: legacy, role_name: role }))]);
    const result = await verifyMember(config(), TOKEN, t.fetcher);
    assert.deepEqual(result, { id: 41, login: "fixture-person", role });
    assert.ok(Object.isFrozen(result));
    assert.deepEqual(t.calls.map(({ url }) => url), [
      API + "/user",
      API + "/repos/fixture-owner/fixture-repo",
      API + "/repos/fixture-owner/fixture-repo/collaborators/fixture-person/permission",
    ]);
    for (const { options } of t.calls) {
      assert.equal(options.method, "GET");
      assert.equal(options.redirect, "error");
      assert.equal(new Headers(options.headers).get("authorization"), "Bearer " + TOKEN);
      assert.equal(options.body, undefined);
      assert.ok(options.signal instanceof AbortSignal);
    }
  }
});

test("invalid configuration and exchange input never call transport", async () => {
  const t = transport([]);
  for (const changes of [
    { repoId: true }, { repoId: 2 ** 53 }, { ownerId: "99" }, { ownerLogin: "other/path" },
    { repoName: ".." }, { repoName: "other/path" }, { clientSecret: "" },
    { origin: "http://rooms.example.test" }, { origin: "https://rooms.example.test/" },
    { origin: "https://user@rooms.example.test" }, { origin: "https://rooms.example.test?q=1" },
  ]) {
    assert.equal(await exchangeCode(config(changes), CODE, VERIFIER, t.fetcher), null);
    assert.equal(await verifyMember(config(changes), TOKEN, t.fetcher), null);
  }
  for (const [code, verifier] of [[null, VERIFIER], ["x\n", VERIFIER],
    [CODE, "v".repeat(42)], [CODE, "v".repeat(129)], [CODE, "x/".repeat(22)]]) {
    assert.equal(await exchangeCode(config(), code, verifier, t.fetcher), null);
  }
  assert.equal(await verifyMember(config(), "token\r\n", t.fetcher), null);
  assert.equal(t.calls.length, 0);
});

test("malformed or failed token responses and oversized or redirected bodies deny", async () => {
  for (const response of [
    json({}), json({ access_token: TOKEN }), json({ access_token: TOKEN, token_type: "other" }),
    json({ access_token: "bad\nvalue", token_type: "bearer" }),
    json({ access_token: TOKEN, token_type: "bearer", expires_in: false }),
    json({ error: "denied", access_token: TOKEN, token_type: "bearer" }),
    json({ access_token: TOKEN, token_type: "bearer" }, 401),
    new Response("x".repeat(65537), { headers: { "content-type": "application/json" } }),
    new Response("{}", { headers: { "content-type": "application/json", "content-length": "65537" } }),
    new Response("{}", { headers: { "content-type": "text/plain" } }),
    new Response(new Uint8Array([255]), { headers: { "content-type": "application/json" } }),
    { ok: true, redirected: true },
    new Error("synthetic transport failure"),
  ]) {
    const t = transport([response]);
    assert.equal(await exchangeCode(config(), CODE, VERIFIER, t.fetcher), null);
    assert.equal(t.calls.length, 1);
  }
});

test("invalid user or repository ends verification before any derived permission request", async () => {
  for (const bad of [
    user({ id: true }), user({ id: 2 ** 53 }), user({ login: "other/path" }), user({ type: "Bot" }),
  ]) {
    const t = transport([json(bad)]);
    assert.equal(await verifyMember(config(), TOKEN, t.fetcher), null);
    assert.equal(t.calls.length, 1);
  }
  for (const bad of [
    repo({ id: 74 }), repo({ owner: { id: 100, login: "fixture-owner" } }),
    repo({ name: "other" }), repo({ archived: true }), repo({ disabled: "false" }),
  ]) {
    const t = transport([json(user()), json(bad)]);
    assert.equal(await verifyMember(config(), TOKEN, t.fetcher), null);
    assert.equal(t.calls.length, 2);
  }
});

test("revoked, custom, inconsistent and mismatched collaborator responses deny without caching", async () => {
  const sequence = transport([
    json(user()), json(repo()), json(permission()),
    json(user()), json(repo()), json(permission({ permission: "read", role_name: "read" })),
  ]);
  assert.deepEqual(await verifyMember(config(), TOKEN, sequence.fetcher),
                   { id: 41, login: "fixture-person", role: "maintain" });
  assert.equal(await verifyMember(config(), TOKEN, sequence.fetcher), null);
  assert.equal(sequence.calls.length, 6);
  for (const bad of [
    permission({ permission: "write", role_name: "custom" }),
    permission({ permission: "admin", role_name: "write" }),
    permission({ user: user({ id: 42 }) }),
    permission({ user: user({ login: "fixture-other" }) }),
    permission({ user: user({ type: "Bot" }) }),
    permission({ user: user({ role_name: "read" }) }),
  ]) {
    const t = transport([json(user()), json(repo()), json(bad)]);
    assert.equal(await verifyMember(config(), TOKEN, t.fetcher), null);
  }
});

test("configuration stays pinned across asynchronous provider reads", async () => {
  const cfg = config();
  const t = transport([json(user()), json(repo()), json(permission())]);
  const fetcher = async (url, options) => {
    // The provider adapter is trusted, but accidental mutation of its input
    // configuration during a request must not change that request's identity.
    cfg.repoName = "replacement";
    cfg.repoId = 74;
    return t.fetcher(url, options);
  };
  assert.deepEqual(await verifyMember(cfg, TOKEN, fetcher),
                   { id: 41, login: "fixture-person", role: "maintain" });
  assert.equal(t.calls[1].url, API + "/repos/fixture-owner/fixture-repo");
});

test("deadline aborts a stalled trusted transport", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let signal;
  const fetcher = async (_url, options) => {
    signal = options.signal;
    return new Promise(() => {});
  };
  const pending = exchangeCode(config(), CODE, VERIFIER, fetcher);
  t.mock.timers.tick(5000);
  assert.equal(await pending, null);
  assert.equal(signal.aborted, true);
});

test("deadline cancels a stalled response body", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let cancelled = false;
  const body = new ReadableStream({
    pull() { return new Promise(() => {}); },
    cancel() { cancelled = true; },
  });
  const fixture = new Response(body, { headers: { "content-type": "application/json" } });
  const pending = exchangeCode(config(), CODE, VERIFIER, async () => fixture);
  await Promise.resolve();
  await Promise.resolve();
  t.mock.timers.tick(5000);
  assert.equal(await pending, null);
  assert.equal(cancelled, true);
});
