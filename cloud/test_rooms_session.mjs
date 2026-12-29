import test from "node:test";
import assert from "node:assert/strict";
import {
  beginLogin, readLoginState, issueSession, openSession, randomToken,
} from "./rooms_session.mjs";

const NOW = 1_000_000;
const key = () => randomToken();
const tokenPattern = /^[A-Za-z0-9_-]{43}$/;

function tamper(cookie) {
  const parts = cookie.split(".");
  const chars = parts.at(-1).split("");
  const index = Math.floor(chars.length / 2);
  chars[index] = chars[index] === "A" ? "B" : "A";
  parts[parts.length - 1] = chars.join("");
  return parts.join(".");
}

async function digest(value) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value)));
}

function asHex(bytes) {
  return [...bytes].map((x) => x.toString(16).padStart(2, "0")).join("");
}

function b64url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

function session() {
  return {
    token: "fictional-provider-token",
    userId: 73,
    login: "fixture-member",
    csrf: randomToken(),
    exp: NOW + 900_000,
  };
}

test("secure opaque token shape and independent login PKCE/state hash", async () => {
  const secret = key();
  const pending = await beginLogin(secret, NOW);
  assert.deepEqual(Object.keys(pending).sort(), ["challenge", "cookie", "state", "stateHash"]);
  assert.match(pending.state, tokenPattern);
  assert.match(pending.challenge, tokenPattern);
  assert.match(pending.stateHash, /^[a-f0-9]{64}$/);
  const opened = await readLoginState(secret, pending.cookie, pending.state, NOW + 1);
  assert.match(opened.verifier, tokenPattern);
  assert.notEqual(opened.verifier, pending.state);
  assert.deepEqual(Object.keys(opened).sort(), ["stateHash", "verifier"]);
  assert.equal(pending.challenge, b64url(await digest(opened.verifier)));
  assert.equal(opened.stateHash, asHex(await digest(pending.state)));
  assert.equal(opened.stateHash, pending.stateHash);
  assert.equal(pending.cookie.includes(opened.verifier), false);
  assert.equal(pending.cookie.includes(pending.state), false);
  // This is a read, not a consume. The external one-use ledger owns replay.
  assert.deepEqual(await readLoginState(secret, pending.cookie, pending.state, NOW + 2), opened);
  const next = await beginLogin(secret, NOW);
  assert.notEqual(next.cookie, pending.cookie);
  assert.notEqual(next.state, pending.state);
});

test("login cookie rejects expiration, clock regression, wrong state and authentication failure", async () => {
  const secret = key();
  const pending = await beginLogin(secret, NOW);
  assert.ok(await readLoginState(secret, pending.cookie, pending.state, NOW + 299_999));
  assert.equal(await readLoginState(secret, pending.cookie, pending.state, NOW + 300_000), null);
  assert.equal(await readLoginState(secret, pending.cookie, pending.state, NOW - 1), null);
  assert.equal(await readLoginState(secret, pending.cookie, randomToken(), NOW), null);
  assert.equal(await readLoginState(key(), pending.cookie, pending.state, NOW), null);
  assert.equal(await readLoginState(secret, tamper(pending.cookie), pending.state, NOW), null);
  for (const invalid of [null, true, "", "v1.invalid", "x".repeat(4097)]) {
    assert.equal(await readLoginState(secret, invalid, pending.state, NOW), null);
  }
});

test("session round trips only the exact trusted fields and has no refresh", async () => {
  const secret = key();
  const data = session();
  const cookie = await issueSession(secret, data, NOW);
  assert.equal(cookie.includes(data.token), false);
  assert.equal(cookie.includes(data.csrf), false);
  assert.deepEqual(await openSession(secret, cookie, NOW), data);
  assert.deepEqual(await openSession(secret, cookie, data.exp - 1), data);
  assert.equal(await openSession(secret, cookie, data.exp), null);
  assert.equal(await openSession(secret, cookie, NOW - 1), null);
  assert.equal(await openSession(key(), cookie, NOW), null);
  assert.equal(await openSession(secret, tamper(cookie), NOW), null);
  assert.notEqual(await issueSession(secret, data, NOW), cookie);
});

test("login and session seals cannot cross purposes", async () => {
  const secret = key();
  const pending = await beginLogin(secret, NOW);
  const cookie = await issueSession(secret, session(), NOW);
  assert.equal(await openSession(secret, pending.cookie, NOW), null);
  assert.equal(await readLoginState(secret, cookie, pending.state, NOW), null);
});

test("seals authenticate the purpose domain, not just the parsed shape", async () => {
  const secret = key();
  const pending = await beginLogin(secret, NOW);
  const decode = (value) => Uint8Array.from(atob(value.replaceAll("-", "+").replaceAll("_", "/") +
    "=".repeat((4 - value.length % 4) % 4)), (character) => character.charCodeAt(0));
  const imported = await crypto.subtle.importKey("raw", decode(secret), "AES-GCM", false, ["decrypt"]);
  const [, nonce, body] = pending.cookie.split(".");
  const decrypt = (purpose) => crypto.subtle.decrypt({
    name: "AES-GCM", iv: decode(nonce), tagLength: 128,
    additionalData: new TextEncoder().encode("simple-mcp-chat-cookie-v1:" + purpose),
  }, imported, decode(body));
  const record = JSON.parse(new TextDecoder().decode(await decrypt("login")));
  assert.equal(record.state, pending.state);
  await assert.rejects(decrypt("session"));
});

test("strict inputs never coerce clock objects or retain hidden session fields", async () => {
  const secret = key();
  let coerced = false;
  const badClock = { valueOf() { coerced = true; return NOW; } };
  await assert.rejects(beginLogin(secret, badClock));
  assert.equal(coerced, false);
  const withSymbol = {...session(), [Symbol("hidden")]: true};
  await assert.rejects(issueSession(secret, withSymbol, NOW));
  const hidden = session();
  Object.defineProperty(hidden, "hidden", {value: true});
  await assert.rejects(issueSession(secret, hidden, NOW));
  let accessed = false;
  const withGetter = session();
  Object.defineProperty(withGetter, "token", {
    enumerable: true, get() { accessed = true; return "fictional"; },
  });
  await assert.rejects(issueSession(secret, withGetter, NOW));
  assert.equal(accessed, false);
});

test("malformed key, clock and session fields fail closed", async () => {
  const secret = key();
  const valid = session();
  const cookie = await issueSession(secret, valid, NOW);
  for (const badKey of [null, 123, "", "A".repeat(42), "A".repeat(43)+"=", "B".repeat(43)]) {
    await assert.rejects(beginLogin(badKey, NOW));
    await assert.rejects(issueSession(badKey, valid, NOW));
    assert.equal(await openSession(badKey, cookie, NOW), null);
  }
  for (const badTime of [-1, true, 1.1, NaN, Infinity, "1000000", Number.MAX_SAFE_INTEGER + 1]) {
    await assert.rejects(beginLogin(secret, badTime));
    await assert.rejects(issueSession(secret, valid, badTime));
    assert.equal(await openSession(secret, cookie, badTime), null);
  }
  for (const change of [
    {exp: NOW}, {exp: NOW+900_001}, {exp: NOW+1.5}, {exp: true},
    {userId: 0}, {userId: true}, {userId: Number.MAX_SAFE_INTEGER+1},
    {login: "invalid/member"}, {login: "a".repeat(40)},
    {csrf: "A".repeat(42)}, {csrf: null}, {csrf: "B".repeat(43)},
    {token: ""}, {token: "fictional\nvalue"}, {token: "x".repeat(1025)},
    {unexpected: true},
  ]) {
    await assert.rejects(issueSession(secret, {...valid, ...change}, NOW));
  }
  const {token: omitted, ...missing} = valid;
  await assert.rejects(issueSession(secret, missing, NOW));
});

test("cookie syntax, version and bounded state fail closed without exposed values", async () => {
  const secret = key();
  const pending = await beginLogin(secret, NOW);
  const data = session();
  const cookie = await issueSession(secret, data, NOW);
  for (const invalid of [cookie+"=", cookie.replace(/^v1/, "v2"), "x".repeat(5000), null]) {
    assert.equal(await openSession(secret, invalid, NOW), null);
  }
  for (const invalid of [null, true, "x".repeat(10000), pending.state+"=", "B".repeat(43)]) {
    assert.equal(await readLoginState(secret, pending.cookie, invalid, NOW), null);
  }
});
