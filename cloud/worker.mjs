// Dedicated hosted human chat. No computer-control or agent execution surface.
import { RoomStore, validRoomBody } from "./rooms_store.mjs";
import * as github from "./github_auth.mjs";
import * as sessionCrypto from "./rooms_session.mjs";
import { renderLogin, renderRoom } from "./rooms_view.mjs";
import { ROOM_LIVE_SCRIPT } from "./room_live.mjs";
import { createRoomEventStream } from "./room_stream.mjs";

const PAGE = 50;
const MAX_FORM_BYTES = 65536;
const LOGIN_MS = 300000;
const SESSION_MS = 900000;
const ROLE = new Set(["admin", "maintain", "write"]);
const ROUTES = new Set(["/", "/auth/github/start", "/auth/github/callback", "/room", "/room/post", "/auth/logout", "/assets/room-live.js", "/room/events"]);

function configFrom(env) {
  const repoId = Number(env.REPO_ID), ownerId = Number(env.OWNER_ID);
  const origin = env.ORIGIN;
  if (typeof origin !== "string" || !origin.startsWith("https://") || new URL(origin).origin !== origin ||
      !Number.isSafeInteger(repoId) || repoId <= 0 || !Number.isSafeInteger(ownerId) || ownerId <= 0 ||
      String(repoId) !== String(env.REPO_ID) || String(ownerId) !== String(env.OWNER_ID) ||
      typeof env.GITHUB_CLIENT_ID !== "string" || !env.GITHUB_CLIENT_ID.length ||
      typeof env.GITHUB_CLIENT_SECRET !== "string" || !env.GITHUB_CLIENT_SECRET.length ||
      typeof env.SESSION_KEY !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(env.SESSION_KEY) ||
      typeof env.OWNER_LOGIN !== "string" || typeof env.REPO_NAME !== "string") throw new Error("Unconfigured room");
  return { origin, repoId, ownerId, ownerLogin: env.OWNER_LOGIN, repoName: env.REPO_NAME,
    clientId: env.GITHUB_CLIENT_ID, clientSecret: env.GITHUB_CLIENT_SECRET };
}
function response(status, text, { html=false, location, cookies=[], formPage=false, live=false, script=false, eventStream=false }={}) {
  const headers = new Headers({
    "content-type": eventStream ? "text/event-stream; charset=utf-8" : script ? "text/javascript; charset=utf-8" : html ? "text/html; charset=utf-8" : "text/plain; charset=utf-8",
    "cache-control":eventStream ? "no-store, no-transform" : "no-store", "x-content-type-options":"nosniff",
    // Native browser form submissions under no-referrer send Origin: null.
    // Keep OAuth redirects private; only the authenticated form document
    // may send a same-origin referrer, never one to external sites.
    "referrer-policy":formPage ? "same-origin" : "no-referrer",
    "content-security-policy":"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'" + (live ? "; script-src 'self'; connect-src 'self'" : ""),
    "x-robots-tag":"noindex, nofollow", "permissions-policy":"camera=(), microphone=(), geolocation=()",
    "strict-transport-security":"max-age=31536000"
  });
  if (location) headers.set("location",location);
  for (const value of cookies) headers.append("set-cookie",value);
  return new Response(text,{ status, headers });
}
function cookieValue(request,name) {
  const raw=request.headers.get("cookie")||"";
  if (raw.length>10000) return null;
  const found=raw.split(";").map(x=>x.trim()).filter(x=>x.startsWith(name+"="));
  if (found.length!==1) return null;
  const value=found[0].slice(name.length+1);
  return /^[A-Za-z0-9_.-]{1,4096}$/.test(value)?value:null;
}
function cookie(name,value,maxAge,path="/") {
  if (value && !/^[A-Za-z0-9_.-]{1,4096}$/.test(value)) throw new Error("Invalid sealed cookie");
  return `${name}=${value}; Path=${path}; Max-Age=${maxAge}; Secure; HttpOnly; SameSite=Lax`;
}
async function digest(value) {
  const bytes=await crypto.subtle.digest("SHA-256",new TextEncoder().encode(value));
  return Array.from(new Uint8Array(bytes),b=>b.toString(16).padStart(2,"0")).join("");
}
function exactToken(a,b) {
  if(typeof a!=="string"||typeof b!=="string"||a.length!==43||b.length!==43) return false;
  let diff=0; for(let i=0;i<43;i++) diff|=a.charCodeAt(i)^b.charCodeAt(i); return diff===0;
}
function boundedMember(member) {
  return member && Number.isSafeInteger(member.id) && member.id>0 &&
    typeof member.login==="string" && /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$/.test(member.login) && ROLE.has(member.role);
}
function exactQuery(url, names) {
  return Array.from(url.searchParams.keys()).length===names.length && names.every(n=>url.searchParams.getAll(n).length===1);
}
async function form(request,fields) {
  if(request.headers.get("content-type")?.split(";")[0].trim().toLowerCase()!=="application/x-www-form-urlencoded"||!request.body) throw new TypeError("Invalid form");
  const length=request.headers.get("content-length");
  if(length!==null && (!/^\d{1,5}$/.test(length)||Number(length)>MAX_FORM_BYTES)) throw new TypeError("Oversized form");
  const reader=request.body.getReader(); let lengthRead=0; const chunks=[];
  try {for(;;) {const {done,value}=await reader.read(); if(done) break; lengthRead+=value.byteLength; if(lengthRead>MAX_FORM_BYTES) {await reader.cancel(); throw new TypeError("Oversized form");} chunks.push(value);}}
  finally {reader.releaseLock();}
  if(length!==null && lengthRead!==Number(length)) throw new TypeError("Invalid length");
  const bytes=new Uint8Array(lengthRead); let offset=0; for(const part of chunks){bytes.set(part,offset);offset+=part.length;}
  const raw=new TextDecoder("utf-8",{fatal:true}).decode(bytes);
  if(/%(?![a-fA-F0-9]{2})/.test(raw)) throw new TypeError("Invalid form encoding");
  const pairs=raw.split("&").map(part=>{const at=part.indexOf("=");if(at<1)throw new TypeError("Invalid form");return [decodeURIComponent(part.slice(0,at).replace(/\+/g," ")),decodeURIComponent(part.slice(at+1).replace(/\+/g," "))];});
  if(pairs.length!==fields.length||new Set(pairs.map(p=>p[0])).size!==fields.length||!fields.every(k=>pairs.some(p=>p[0]===k))) throw new TypeError("Invalid form fields");
  return Object.fromEntries(pairs);
}
function cursor(url) {
  if(!url.search) return 0;
  if(!exactQuery(url,["after"])) return null;
  const s=url.searchParams.get("after");
  if(!/^(0|[1-9]\d{0,15})$/.test(s))return null;
  const n=Number(s);return Number.isSafeInteger(n)&&n>=0?n:null;
}

export function createHandler({store,auth=github,session=sessionCrypto}) {
  return async (request,env) => {
    let config;
    try {config=configFrom(env);} catch {return response(503,"Room not configured");}
    const url=new URL(request.url), path=url.pathname, now=Date.now();
    if(url.origin!==config.origin) return response(403,"Room access denied");
    if(!ROUTES.has(path)) return response(404,"Not found");
    const method=request.method;
    if((path==="/room/post"||path==="/auth/logout")?method!=="POST":method!=="GET") return response(405,"Method not allowed");
    if((method==="POST"||path==="/room/events"&&request.headers.has("origin"))&&request.headers.get("origin")!==config.origin) return response(403,"Room access denied");
    try {
      if(path==="/assets/room-live.js") {
        if(url.search)return response(400,"Invalid request");
        return response(200,ROOM_LIVE_SCRIPT,{script:true});
      }
      if(path==="/auth/github/start") {
        if(url.search)return response(400,"Invalid login request");
        const pending=await session.beginLogin(env.SESSION_KEY,now);
        if(!await store.beginState(pending.stateHash,now+LOGIN_MS,now))return response(503,"Login temporarily unavailable");
        const authUrl=new URL("https://github.com/login/oauth/authorize");
        for(const [k,v] of Object.entries({client_id:config.clientId,redirect_uri:config.origin+"/auth/github/callback",state:pending.state,code_challenge:pending.challenge,code_challenge_method:"S256",allow_signup:"false"})) authUrl.searchParams.set(k,v);
        return response(303,"Continue with GitHub",{location:authUrl.href,cookies:[cookie("rooms_login",pending.cookie,300,"/auth/github/callback")]});
      }
      if(path==="/auth/github/callback") {
        // GitHub includes its OAuth issuer in current authorization responses.
        // Accept only the exact canonical issuer, alongside the legacy two-field
        // response. Never accept a caller-chosen provider or duplicate fields.
        const validCallback=exactQuery(url,["code","state"]) ||
          (exactQuery(url,["code","state","iss"]) &&
            url.searchParams.get("iss")==="https://github.com/login/oauth");
        if(!validCallback)return response(403,"Login denied");
        const sealed=cookieValue(request,"rooms_login"), code=url.searchParams.get("code"), state=url.searchParams.get("state");
        if(!sealed||!/^[A-Za-z0-9_-]{43}$/.test(state)||!/^[-\x21-\x7e]{1,512}$/.test(code))return response(403,"Login denied");
        const pending=await session.readLoginState(env.SESSION_KEY,sealed,state,now);
        if(!pending||!await store.consumeState(pending.stateHash,now))return response(403,"Login denied");
        const token=await auth.exchangeCode(config,code,pending.verifier);
        const member=token?await auth.verifyMember(config,token):null;
        if(!boundedMember(member))return response(403,"Room access denied",{cookies:[cookie("rooms_login","",0,"/auth/github/callback")]});
        const issued=Date.now(), exp=issued+SESSION_MS;
        const sealedSession=await session.issueSession(env.SESSION_KEY,{token,userId:member.id,login:member.login,csrf:session.randomToken(),exp},issued);
        if(!await store.beginSession(await digest(sealedSession),exp,issued))return response(503,"Room temporarily unavailable");
        return response(303,"Signed in",{location:"/room",cookies:[cookie("rooms_login","",0,"/auth/github/callback"),cookie("rooms_session",sealedSession,900)]});
      }
      const sealed=cookieValue(request,"rooms_session");
      if(path==="/") {
        if(url.search)return response(400,"Invalid request");
        if(sealed)return response(303,"Open room",{location:"/room"});
        return response(200,renderLogin(),{html:true});
      }
      if(!sealed)return response(401,"Sign in required");
      const hash=await digest(sealed), current=await session.openSession(env.SESSION_KEY,sealed,now);
      if(!current||!await store.activeSession(hash,now))return response(401,"Sign in required",{cookies:[cookie("rooms_session","",0)]});
      if(path==="/auth/logout") {
        if(url.search)return response(400,"Invalid request");
        const data=await form(request,["csrf"]);
        if(!exactToken(data.csrf,current.csrf))return response(403,"Room access denied");
        await store.revokeSession(hash);
        return response(303,"Signed out",{location:"/",cookies:[cookie("rooms_session","",0)]});
      }
      let data=null;
      if(path==="/room/post") {
        if(url.search)return response(400,"Invalid request");
        data=await form(request,["body","csrf","request_id"]);
        if(!exactToken(data.csrf,current.csrf))return response(403,"Room access denied");
        if(!validRoomBody(data.body)||!/^[-A-Za-z0-9_]{1,128}$/.test(data.request_id))return response(400,"Invalid message");
      }
      const member=await auth.verifyMember(config,current.token), checked=Date.now();
      if(!boundedMember(member)||member.id!==current.userId||member.login!==current.login||!await store.activeSession(hash,checked)) {
        await store.revokeSession(hash);
        return response(403,"Room access denied",{cookies:[cookie("rooms_session","",0)]});
      }
      if(path==="/room/events") {
        const after=cursor(url);
        if(!exactQuery(url,["after"])||after===null)return response(400,"Invalid cursor");
        const stream=createRoomEventStream({after,
          isActive:()=>store.activeSession(hash,Date.now()),
          readCursor:()=>store.readLatestCursor(config.repoId)
        });
        return response(200,stream,{eventStream:true});
      }
      if(path==="/room") {
        const after=cursor(url); if(after===null)return response(400,"Invalid cursor");
        const latest=!url.search;
        const rows=latest ? await store.readLatestMessages(config.repoId,PAGE) : await store.readMessages(config.repoId,after,PAGE+1);
        return response(200,renderRoom({member,messages:rows.slice(0,PAGE),csrf:current.csrf,requestId:session.randomToken(),after,hasMore:!latest&&rows.length>PAGE,pageLimit:PAGE,latest}),{html:true,formPage:true,live:latest});
      }
      if(!await store.activeSession(hash,Date.now()))return response(403,"Room access denied");
      await store.appendMessage(config.repoId,member,data.body,data.request_id,Date.now());
      return response(303,"Message posted",{location:"/room"});
    } catch(error) {
      // No provider, credential or database detail is exposed.
      return response(error instanceof TypeError||error instanceof URIError?400:503,"Room request could not be completed");
    }
  };
}
export default { async fetch(request,env) {
  if(!env.ROOM_DB)return response(503,"Room not configured");
  return createHandler({store:new RoomStore(env.ROOM_DB)})(request,env);
}};
