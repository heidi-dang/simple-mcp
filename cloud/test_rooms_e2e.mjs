// In-process qualification across the actual Worker, AES-GCM cookie,
// provider adapter and SQLite-equivalent D1 storage. All identities and
// tokens are invented. The recording transport never contacts a provider.
import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { createHandler } from "./worker.mjs";
import { RoomStore } from "./rooms_store.mjs";
import * as session from "./rooms_session.mjs";
import * as github from "./github_auth.mjs";

const ORIGIN = "https://rooms.fixture.invalid";
const env = Object.freeze({
  ORIGIN, REPO_ID:"718", OWNER_ID:"101", OWNER_LOGIN:"fixture-owner", REPO_NAME:"private-fixture",
  GITHUB_CLIENT_ID:"fixture-client", GITHUB_CLIENT_SECRET:"invented-client-secret",
  SESSION_KEY:Buffer.alloc(32, 13).toString("base64url"),
});
const API = "https://api.github.com";
const TOKEN_ENDPOINT = "https://github.com/login/oauth/access_token";
const REPO = API + "/repos/fixture-owner/private-fixture";
const ALICE = { id:101, login:"fixture-owner", type:"User" };
const BOB = { id:202, login:"fixture-member", type:"User" };
const TOKEN_A = "invented-provider-token-alice";
const TOKEN_B = "invented-provider-token-bob";
const sha = value => createHash("sha256").update(value).digest("hex");
const schema = readFileSync(new URL("./schema.sql", import.meta.url), "utf8");

function localD1(t) {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(schema);
  t.after(() => sqlite.close());
  return {
    sqlite,
    prepare(sql) {
      const statement = sqlite.prepare(sql);
      return { bind(...params) {
        assert(params.every(value => typeof value === "string" || Number.isSafeInteger(value)));
        return {
          async first() { return statement.get(...params) ?? null; },
          async all() { return { success:true, results:statement.all(...params) }; },
          async run() { return { success:true, meta:{changes:Number(statement.run(...params).changes)} }; },
        };
      }};
    },
  };
}

function provider() {
  const calls = [], challenges = new Map();
  const identities = new Map([[TOKEN_A, ALICE], [TOKEN_B, BOB]]);
  const roles = new Map([[TOKEN_A,"admin"], [TOKEN_B,"write"]]);
  const codes = new Map([["fixture-code-a",TOKEN_A], ["fixture-code-b",TOKEN_B]]);
  const json = value => new Response(JSON.stringify(value), {
    status:200, headers:{"content-type":"application/json; charset=utf-8"},
  });
  async function fetcher(url, options) {
    assert.equal(options.redirect,"error");
    assert(options.signal instanceof AbortSignal);
    const headers = new Headers(options.headers);
    if (url === TOKEN_ENDPOINT) {
      assert.equal(options.method,"POST");
      const fields = Object.fromEntries(new URLSearchParams(options.body));
      const token = codes.get(fields.code);
      assert(token && challenges.has(fields.code));
      assert.equal(fields.client_id, env.GITHUB_CLIENT_ID);
      assert.equal(fields.client_secret, env.GITHUB_CLIENT_SECRET);
      assert.equal(fields.redirect_uri, ORIGIN+"/auth/github/callback");
      assert.equal(createHash("sha256").update(fields.code_verifier).digest("base64url"),
                   challenges.get(fields.code));
      calls.push({ url, method:"POST", verifier:fields.code_verifier });
      return json({access_token:token,token_type:"bearer",expires_in:3600});
    }
    assert.equal(options.method,"GET");
    const token = (headers.get("authorization")||"").replace(/^Bearer /,"");
    const identity = identities.get(token);
    assert(identity, "only invented provider identities allowed");
    calls.push({url,method:"GET",id:identity.id});
    if (url === API+"/user") return json(identity);
    if (url === REPO) return json({id:718,name:env.REPO_NAME,
      owner:{id:101,login:env.OWNER_LOGIN},archived:false,disabled:false});
    if (url === REPO+"/collaborators/"+identity.login+"/permission") {
      const role=roles.get(token);
      return json({permission:role,role_name:role,user:identity});
    }
    throw new Error("Unexpected fixture provider endpoint");
  }
  return { calls, roles, challenges, auth:{
    exchangeCode:(config,code,verifier) => github.exchangeCode(config,code,verifier,fetcher),
    verifyMember:(config,token) => github.verifyMember(config,token,fetcher),
  }};
}

function cookie(response,name) {
  const value = response.headers.getSetCookie().find(raw => raw.startsWith(name+"="));
  assert(value);
  assert.match(value, /; Secure; HttpOnly; SameSite=Lax$/);
  return value.split(";")[0];
}
const sealed = value => value.slice(value.indexOf("=")+1);
function forms(html) {
  return {
    csrf:html.match(/name="csrf" value="([^"]+)"/)?.[1],
    request_id:html.match(/name="request_id" value="([^"]+)"/)?.[1],
  };
}
function noProviderSecrets(text, verifiers=[]) {
  for (const secret of [env.GITHUB_CLIENT_SECRET, env.SESSION_KEY, TOKEN_A,TOKEN_B,...verifiers]) {
    assert(!text.includes(secret), "provider secret appeared in a client-visible or persisted value");
    assert(!text.includes(Buffer.from(secret).toString("base64url")),
      "encoded provider secret appeared outside its sealed envelope");
  }
}

// A single integrated scenario preserves both members' lifecycles over the
// same actual private SQLite data. Global fetch is blocked as a second guard.
test("actual standalone chat login, two members, digest continuity, revocation and logout", async t => {
  t.mock.method(globalThis,"fetch",async () => { throw new Error("Real fetch forbidden in fixture"); });
  const db=localD1(t), transport=provider();
  const store=new RoomStore(db), handle=createHandler({store,auth:transport.auth});
  const get=(path,sessionCookie="") => handle(new Request(ORIGIN+path,
    {headers:sessionCookie?{Cookie:sessionCookie}:{}}),env);
  const post=(path,sessionCookie,fields) => handle(new Request(ORIGIN+path,{
    method:"POST",headers:{Cookie:sessionCookie,Origin:ORIGIN,
      "Content-Type":"application/x-www-form-urlencoded"},body:new URLSearchParams(fields).toString(),
  }),env);

  async function login(code,expected,token) {
    const start=await get("/auth/github/start");
    assert.equal(start.status,303);
    noProviderSecrets(await start.text());
    const url=new URL(start.headers.get("location"));
    assert.equal(url.origin,"https://github.com");
    assert.equal(url.pathname,"/login/oauth/authorize");
    noProviderSecrets(url.href);
    assert.equal(url.searchParams.get("code_challenge_method"),"S256");
    assert.equal(url.searchParams.get("redirect_uri"),ORIGIN+"/auth/github/callback");
    const state=url.searchParams.get("state"), challenge=url.searchParams.get("code_challenge");
    transport.challenges.set(code,challenge);
    const loginCookie=cookie(start,"rooms_login");
    assert.match(sealed(loginCookie),/^v1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/);
    assert(!loginCookie.includes(state));
    const loginRecord=await session.readLoginState(env.SESSION_KEY,sealed(loginCookie),state,Date.now());
    assert(loginRecord);
    noProviderSecrets(loginCookie,[loginRecord.verifier]);
    assert.equal(loginRecord.stateHash,sha(state));
    const pending=db.sqlite.prepare("SELECT state_hash,expires_ms FROM oauth_states").all();
    assert.equal(pending.length,1);
    assert.equal(pending[0].state_hash,sha(state));
    noProviderSecrets(JSON.stringify(pending),[loginRecord.verifier]);

    const path="/auth/github/callback?"+new URLSearchParams({code,state});
    const callback=await get(path,loginCookie);
    assert.equal(callback.status,303);
    assert.equal(callback.headers.get("location"),"/room");
    assert.equal(db.sqlite.prepare("SELECT count(*) AS n FROM oauth_states").get().n,0);
    const sessionCookie=cookie(callback,"rooms_session");
    assert.match(sealed(sessionCookie),/^v1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/);
    const opened=await session.openSession(env.SESSION_KEY,sealed(sessionCookie),Date.now());
    assert(opened);
    assert.equal(opened.token,token);
    assert.equal(opened.userId,expected.id);
    assert.equal(opened.login,expected.login);
    const sessionDigest=sha(sealed(sessionCookie));
    assert.equal(db.sqlite.prepare("SELECT session_hash FROM active_sessions WHERE session_hash=?")
                          .get(sessionDigest).session_hash,sessionDigest);
    noProviderSecrets(sessionCookie,[loginRecord.verifier]);
    noProviderSecrets(await callback.text(),[loginRecord.verifier]);

    const priorCalls=transport.calls.length;
    assert.equal((await get(path,loginCookie)).status,403);
    assert.equal(transport.calls.length,priorCalls,"duplicate callback cannot contact provider again");
    return {cookie:sessionCookie,digest:sessionDigest,csrf:opened.csrf};
  }

  const landing=await get("/");
  assert.equal(landing.status,200);
  assert.match(await landing.text(),/Sign in with GitHub/);
  assert.equal((await get("/room")).status,401);
  const alice=await login("fixture-code-a",ALICE,TOKEN_A);
  const bob=await login("fixture-code-b",BOB,TOKEN_B);
  assert.equal(db.sqlite.prepare("SELECT count(*) AS n FROM active_sessions").get().n,2);

  const aPage=await get("/room",alice.cookie);
  assert.equal(aPage.status,200);
  const aHtml=await aPage.text(), aForm=forms(aHtml);
  assert.equal(aForm.csrf,alice.csrf);
  assert(aForm.request_id);
  const first={...aForm,body:"Hello <fixture> & welcome"};
  assert.equal((await post("/room/post",alice.cookie,first)).status,303);
  assert.equal((await post("/room/post",alice.cookie,first)).status,303);
  assert.equal(db.sqlite.prepare("SELECT count(*) AS n FROM room_messages").get().n,1);

  const bPage=await get("/room",bob.cookie);
  assert.equal(bPage.status,200);
  const bHtml=await bPage.text(), bForm=forms(bHtml);
  assert.equal(bForm.csrf,bob.csrf);
  assert.match(bHtml,/Hello &lt;fixture&gt; &amp; welcome/);
  assert(!bHtml.includes("Hello <fixture>"));
  assert.equal((await post("/room/post",bob.cookie,{...bForm,body:"Reply in the shared room"})).status,303);

  for (const participant of [alice,bob]) {
    const page=await get("/room",participant.cookie);
    assert.equal(page.status,200);
    assert.equal(page.headers.get("cache-control"),"no-store");
    const html=await page.text();
    assert(html.indexOf("Hello &lt;fixture&gt;") < html.indexOf("Reply in the shared room"));
    assert.match(html,/fixture-member/);
    assert.match(html,/fixture-owner/);
    noProviderSecrets(html,transport.calls.filter(call=>call.verifier).map(call=>call.verifier));
    for (const cookie of [alice.cookie,bob.cookie]) assert(!html.includes(sealed(cookie)));
  }
  const persisted=await store.readMessages(718);
  assert.deepEqual(persisted.map(row=>[row.author_id,row.author_name,row.body]),[
    [101,"fixture-owner",first.body],[202,"fixture-member","Reply in the shared room"],
  ]);
  assert.equal((await store.readMessages(719)).length,0);

  const databaseRows=["room_messages","oauth_states","active_sessions"].map(table=>
    db.sqlite.prepare("SELECT * FROM "+table).all());
  noProviderSecrets(JSON.stringify(databaseRows),transport.calls.filter(call=>call.verifier).map(call=>call.verifier));
  for (const participant of [alice,bob]) assert(!JSON.stringify(databaseRows).includes(sealed(participant.cookie)));

  // Current repository membership is rechecked using actual provider adapter.
  transport.roles.set(TOKEN_A,"read");
  const revoked=await get("/room",alice.cookie);
  assert.equal(revoked.status,403);
  assert(revoked.headers.getSetCookie().some(value=>value.startsWith("rooms_session=;") && value.includes("Max-Age=0")));
  assert(!(await revoked.text()).includes("Reply in the shared room"));
  assert.equal(await store.activeSession(alice.digest,Date.now()),false);
  assert.equal((await post("/room/post",alice.cookie,{...aForm,body:"not accepted"})).status,401);

  const logout=await post("/auth/logout",bob.cookie,{csrf:bob.csrf});
  assert.equal(logout.status,303);
  assert.equal(logout.headers.get("location"),"/");
  assert(logout.headers.getSetCookie().some(value=>value.startsWith("rooms_session=;") && value.includes("Max-Age=0")));
  assert.equal(await store.activeSession(bob.digest,Date.now()),false);
  assert.equal((await get("/room",bob.cookie)).status,401);
  assert.equal((await post("/room/post",bob.cookie,{...bForm,body:"not accepted"})).status,401);
  assert.equal(db.sqlite.prepare("SELECT count(*) AS n FROM active_sessions").get().n,0);
  assert.equal(db.sqlite.prepare("SELECT count(*) AS n FROM room_messages").get().n,2);

  for (const path of ["/tools","/terminal","/tasks","/agent/run","/mcp"]) {
    assert.equal((await get(path)).status,404);
  }
  assert.equal(transport.calls.filter(call=>call.method==="POST").length,2);
});
