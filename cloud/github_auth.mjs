// Human GitHub App login and current repository membership for chat only.
// This provider contract creates no login routes, sessions, agent permissions,
// host controls, or deployment. The caller owns the OAuth state and original
// S256 PKCE challenge/verifier binding and passes a trusted fixed config.
// Tokens remain server-side; never send provider bodies or credentials to the UI.
const TOKEN_URL = "https://github.com/login/oauth/access_token";
const API = "https://api.github.com";
const TIMEOUT_MS = 5000;
const MAX_RESPONSE_BYTES = 65536;
const LOGIN = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$/;
const REPO = /^[A-Za-z0-9_.-]{1,100}$/;
const UNRESERVED = /^[A-Za-z0-9._~-]+$/;
const BEARER = /^[A-Za-z0-9._~+/=-]+$/;
const VISIBLE_ASCII = /^[!-~]+$/;

function record(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function positiveId(value) {
  return Number.isSafeInteger(value) && value > 0;
}

function matches(value, pattern, minimum, maximum) {
  // JavaScript $ may match before a terminal newline; require the full match.
  return typeof value === "string" && value.length >= minimum && value.length <= maximum
    && value.match(pattern)?.[0] === value;
}

function validOrigin(value) {
  if (!matches(value, VISIBLE_ASCII, 1, 2048)) return false;
  try {
    const url = new URL(value);
    return url.protocol === "https:" && url.origin === value
      && !url.username && !url.password;
  } catch {
    return false;
  }
}

function validConfig(config) {
  return record(config) && matches(config.clientId, UNRESERVED, 1, 128)
    && matches(config.clientSecret, VISIBLE_ASCII, 1, 512) && validOrigin(config.origin)
    && positiveId(config.repoId) && positiveId(config.ownerId)
    && matches(config.ownerLogin, LOGIN, 1, 39)
    && matches(config.repoName, REPO, 1, 100)
    && config.repoName !== "." && config.repoName !== "..";
}

function fixedConfig(config) {
  if (!record(config)) return null;
  const snapshot = {
    clientId: config.clientId, clientSecret: config.clientSecret, origin: config.origin,
    repoId: config.repoId, ownerId: config.ownerId,
    ownerLogin: config.ownerLogin, repoName: config.repoName,
  };
  return validConfig(snapshot) ? Object.freeze(snapshot) : null;
}

async function readJson(response, expectedUrl, signal) {
  if (response?.ok !== true || response.status !== 200 || response.redirected === true
      || (response.url && response.url !== expectedUrl)) return null;

  const contentType = response.headers.get("content-type");
  if (typeof contentType !== "string"
      || contentType.split(";")[0].trim().toLowerCase() !== "application/json") return null;
  const length = response.headers.get("content-length");
  if (length !== null && (!matches(length, /^[0-9]+$/, 1, 10)
      || Number(length) > MAX_RESPONSE_BYTES)) return null;
  if (!response.body) return null;

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let size = 0, text = "", complete = false;
  const cancel = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener("abort", cancel, { once: true });
  try {
    while (!signal.aborted) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!(value instanceof Uint8Array)) return null;
      size += value.byteLength;
      if (size > MAX_RESPONSE_BYTES) return null;
      text += decoder.decode(value, { stream: true });
    }
    if (signal.aborted) return null;
    complete = true;
    text += decoder.decode();
    const result = JSON.parse(text);
    return record(result) && !Object.hasOwn(result, "error") ? result : null;
  } finally {
    signal.removeEventListener("abort", cancel);
    if (!complete) {
      // Do not wait on a malicious or stalled response body during cancellation.
      cancel();
    }
    reader.releaseLock();
  }
}

async function requestJson(fetcher, url, options) {
  if (typeof fetcher !== "function") return null;
  const controller = new AbortController();
  let timer;
  const deadline = new Promise(resolve => {
    timer = setTimeout(() => {
      controller.abort();
      resolve(null);
    }, TIMEOUT_MS);
  });
  const request = (async () => {
    try {
      const response = await fetcher(url, {
        ...options, redirect: "error", signal: controller.signal,
      });
      if (controller.signal.aborted) return null;
      return await readJson(response, url, controller.signal);
    } catch {
      // Intentionally omit provider responses and credential-bearing errors.
      return null;
    }
  })();
  try {
    // Also bounds injected transports that ignore AbortSignal.
    return await Promise.race([request, deadline]);
  } finally {
    clearTimeout(timer);
    controller.abort();
  }
}

/** Exchange a code already bound by the caller to its original S256 verifier. */
export async function exchangeCode(config, code, verifier, fetcher = fetch) {
  config = fixedConfig(config);
  if (!config || !matches(code, UNRESERVED, 1, 256)
      || !matches(verifier, UNRESERVED, 43, 128)) return null;
  const response = await requestJson(fetcher, TOKEN_URL, {
    method: "POST",
    headers: {
      "Accept": "application/json",
      "Content-Type": "application/x-www-form-urlencoded",
      "User-Agent": "Simple-MCP-Rooms",
    },
    body: new URLSearchParams({
      client_id: config.clientId, client_secret: config.clientSecret,
      code, redirect_uri: config.origin + "/auth/github/callback",
      code_verifier: verifier,
    }).toString(),
  });
  if (!response || !matches(response.access_token, BEARER, 1, 512)
      || typeof response.token_type !== "string" || response.token_type.length !== 6
      || response.token_type.toLowerCase() !== "bearer"
      || (Object.hasOwn(response, "expires_in")
          && (!positiveId(response.expires_in) || response.expires_in > 2 ** 31 - 1))) return null;
  // Never retain refresh tokens or request broader scopes.
  return response.access_token;
}

function userIdentity(value) {
  if (!record(value) || !positiveId(value.id) || value.type !== "User"
      || !matches(value.login, LOGIN, 1, 39)) return null;
  return { id: value.id, login: value.login };
}

function repositoryMatches(config, repo) {
  return record(repo) && positiveId(repo.id) && repo.id === config.repoId
    && repo.name === config.repoName && record(repo.owner)
    && positiveId(repo.owner.id) && repo.owner.id === config.ownerId
    && repo.owner.login === config.ownerLogin
    && (!Object.hasOwn(repo, "archived") || repo.archived === false)
    && (!Object.hasOwn(repo, "disabled") || repo.disabled === false);
}

/** Obtain current human membership from independent provider responses, no cache. */
export async function verifyMember(config, token, fetcher = fetch) {
  config = fixedConfig(config);
  if (!config || !matches(token, BEARER, 1, 512)) return null;
  const get = url => requestJson(fetcher, url, {
    method: "GET",
    headers: {
      "Accept": "application/vnd.github+json",
      "Authorization": "Bearer " + token,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "Simple-MCP-Rooms",
    },
  });
  const user = userIdentity(await get(API + "/user"));
  if (!user) return null;
  const repoUrl = API + "/repos/" + config.ownerLogin + "/" + config.repoName;
  if (!repositoryMatches(config, await get(repoUrl))) return null;

  // Never construct a provider path from an HTTP caller's claimed identity.
  const permission = await get(repoUrl + "/collaborators/" + user.login + "/permission");
  if (!record(permission)) return null;
  const role = permission.role_name;
  if (!((permission.permission === "admin" && role === "admin")
        || (permission.permission === "write" && (role === "write" || role === "maintain"))))
    return null;
  const collaborator = userIdentity(permission.user);
  if (!collaborator || collaborator.id !== user.id || collaborator.login !== user.login
      || (Object.hasOwn(permission.user, "role_name") && permission.user.role_name !== role))
    return null;
  return Object.freeze({ id: user.id, login: user.login, role });
}
