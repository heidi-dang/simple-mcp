// Standalone chat-only cookie primitives. The authenticated contents returned
// by openSession/readLoginState are for a trusted server-side caller only.
// readLoginState does NOT consume state: an independent one-use ledger must
// atomically claim stateHash before any provider call. No web routes, cookie
// header policy, token exchange, network requests, refresh or logging here.

const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8", { fatal: true });
const LOGIN_MS = 300_000;
const SESSION_MS = 900_000;
const MAX_COOKIE = 4096;
const MAX_TOKEN = 1024;
const B64URL = /^[A-Za-z0-9_-]+$/;
const LOGIN = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$/;
const PROVIDER_TOKEN = /^[!-~]+$/;

function b64url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

function unb64url(value, maxBytes) {
  if (typeof value !== "string" || value.length === 0 ||
      value.length > Math.ceil(maxBytes * 4 / 3) || !B64URL.test(value)) {
    throw new Error("Invalid cookie encoding");
  }
  const padded = value.replaceAll("-", "+").replaceAll("_", "/") + "=".repeat((4 - value.length % 4) % 4);
  const decoded = Uint8Array.from(atob(padded), (char) => char.charCodeAt(0));
  if (decoded.length > maxBytes || b64url(decoded) !== value) {
    throw new Error("Invalid cookie encoding");
  }
  return decoded;
}

function isToken(value) {
  try {
    return typeof value === "string" && value.length === 43 && unb64url(value, 32).length === 32;
  } catch {
    return false;
  }
}

export function randomToken() {
  return b64url(crypto.getRandomValues(new Uint8Array(32)));
}

async function cookieKey(key) {
  if (!isToken(key)) {
    throw new Error("Invalid cookie key");
  }
  return crypto.subtle.importKey("raw", unb64url(key, 32), "AES-GCM", false, ["encrypt", "decrypt"]);
}

function aad(purpose) {
  return encoder.encode("simple-mcp-chat-cookie-v1:" + purpose);
}

async function seal(key, purpose, record) {
  const imported = await cookieKey(key);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const encrypted = await crypto.subtle.encrypt(
    { name: "AES-GCM", iv, additionalData: aad(purpose), tagLength: 128 },
    imported,
    encoder.encode(JSON.stringify(record)),
  );
  const cookie = "v1." + b64url(iv) + "." + b64url(new Uint8Array(encrypted));
  if (cookie.length > MAX_COOKIE) {
    throw new Error("Cookie exceeds supported size");
  }
  return cookie;
}

async function unseal(key, purpose, cookie) {
  if (typeof cookie !== "string" || cookie.length > MAX_COOKIE) {
    return null;
  }
  try {
    const parts = cookie.split(".");
    if (parts.length !== 3 || parts[0] !== "v1") {
      return null;
    }
    const iv = unb64url(parts[1], 12);
    const encrypted = unb64url(parts[2], 3072);
    if (iv.length !== 12 || encrypted.length < 17) {
      return null;
    }
    const imported = await cookieKey(key);
    const opened = await crypto.subtle.decrypt(
      { name: "AES-GCM", iv, additionalData: aad(purpose), tagLength: 128 },
      imported,
      encrypted,
    );
    const plaintext = decoder.decode(opened);
    const record = JSON.parse(plaintext);
    // Reject ambiguous duplicate keys and noncanonical serialization even
    // when the caller already has access to the sealing key.
    return JSON.stringify(record) === plaintext ? record : null;
  } catch {
    return null;
  }
}

function validTime(value) {
  return Number.isSafeInteger(value) && value >= 0;
}

function validExpiry(issued, exp, now, limit) {
  return validTime(issued) && validTime(exp) && validTime(now) &&
    issued <= now && now < exp && exp > issued && exp - issued <= limit;
}

function exactFields(record, names) {
  return record !== null && typeof record === "object" &&
    Object.getPrototypeOf(record) === Object.prototype &&
    Reflect.ownKeys(record).length === names.length &&
    names.every((name) => {
      const descriptor = Object.getOwnPropertyDescriptor(record, name);
      return descriptor !== undefined && descriptor.enumerable && Object.hasOwn(descriptor, "value");
    });
}

function sameToken(left, right) {
  if (!isToken(left) || !isToken(right)) {
    return false;
  }
  let difference = 0;
  for (let i = 0; i < left.length; i++) {
    difference |= left.charCodeAt(i) ^ right.charCodeAt(i);
  }
  return difference === 0;
}

async function digest(value) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", encoder.encode(value)));
}

async function stateDigest(state) {
  return [...await digest(state)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

export async function beginLogin(key, nowMs) {
  if (!validTime(nowMs)) {
    throw new Error("Invalid login lifetime");
  }
  const exp = nowMs + LOGIN_MS;
  if (!validTime(exp)) {
    throw new Error("Invalid login lifetime");
  }
  const state = randomToken();
  const verifier = randomToken();
  if (sameToken(state, verifier)) {
    throw new Error("Unable to allocate distinct login state");
  }
  const challenge = b64url(await digest(verifier));
  const stateHash = await stateDigest(state);
  const cookie = await seal(key, "login", { state, verifier, iat: nowMs, exp });
  return { state, challenge, cookie, stateHash };
}

export async function readLoginState(key, cookie, state, nowMs) {
  if (!isToken(state) || !validTime(nowMs)) {
    return null;
  }
  const record = await unseal(key, "login", cookie);
  if (!exactFields(record, ["state", "verifier", "iat", "exp"]) ||
      !validExpiry(record.iat, record.exp, nowMs, LOGIN_MS) ||
      !sameToken(record.state, state) || !isToken(record.verifier) ||
      sameToken(record.state, record.verifier)) {
    return null;
  }
  return { verifier: record.verifier, stateHash: await stateDigest(state) };
}

const SESSION_FIELDS = ["token", "userId", "login", "csrf", "exp"];

function validSession(record, nowMs) {
  return exactFields(record, SESSION_FIELDS) &&
    typeof record.token === "string" && record.token.length > 0 &&
    record.token.length <= MAX_TOKEN && PROVIDER_TOKEN.test(record.token) &&
    Number.isSafeInteger(record.userId) && record.userId > 0 &&
    typeof record.login === "string" && record.login.length <= 39 && LOGIN.test(record.login) &&
    isToken(record.csrf) && validExpiry(nowMs, record.exp, nowMs, SESSION_MS);
}

export async function issueSession(key, record, nowMs) {
  if (!validSession(record, nowMs)) {
    throw new Error("Invalid session evidence");
  }
  // Retain only the explicit trusted fields; expiry is not extended.
  const { token, userId, login, csrf, exp } = record;
  return seal(key, "session", { token, userId, login, csrf, exp, iat: nowMs });
}

export async function openSession(key, cookie, nowMs) {
  if (!validTime(nowMs)) {
    return null;
  }
  const record = await unseal(key, "session", cookie);
  if (!exactFields(record, [...SESSION_FIELDS, "iat"]) ||
      !validExpiry(record.iat, record.exp, nowMs, SESSION_MS)) {
    return null;
  }
  const { token, userId, login, csrf, exp } = record;
  const session = { token, userId, login, csrf, exp };
  return validSession(session, nowMs) ? session : null;
}
