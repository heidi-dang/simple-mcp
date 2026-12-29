import { test } from "node:test";
import assert from "node:assert/strict";
import { runInNewContext } from "node:vm";
import { createHandler } from "./worker.mjs";

const env={ORIGIN:"https://rooms.fixture.invalid",REPO_ID:"1001",OWNER_ID:"101",OWNER_LOGIN:"fixture-owner",REPO_NAME:"fixture",GITHUB_CLIENT_ID:"fixture",GITHUB_CLIENT_SECRET:"fixture",SESSION_KEY:"A".repeat(43)};

async function browser(outcome, hidden=false) {
  const script=await createHandler({store:{}})(new Request(env.ORIGIN+"/assets/room-live.js"),env);
  assert.equal(script.status,200);
  const events=[], scheduled=[], draft={value:"Unsent draft"};
  const oldThread={scrollHeight:1000,scrollTop:700,clientHeight:300};
  const incomingThread={scrollHeight:1200,scrollTop:0,clientHeight:300};
  const panel={outerHTML:"old",dataset:{live:"true"},querySelector:()=>oldThread,
    contains:()=>false,replaceWith(p){events.push("replaced");current=p;},remove(){events.push("removed");current=null;}};
  const incoming={outerHTML:"new",dataset:{live:"true"},querySelector:()=>incomingThread,contains:()=>false};
  let current=panel;
  const button={disabled:false};
  const status={textContent:""};
  const compose={querySelectorAll:()=>[button],addEventListener() {}};
  const document={hidden,activeElement:null,querySelector(s){
    if(s==="#conversation-panel")return current;
    if(s==="#live-status")return status;
    if(s===".compose")return compose;
    return null;
  },importNode(p){return p;}};
  const ctx={
    document,DOMParser:class {parseFromString(){return {querySelector:()=>incoming};}},
    navigator:{onLine:true},AbortController,
    setTimeout(fn,ms){scheduled.push({fn,ms});return scheduled.length;},clearTimeout(){},
    fetch:async (url,opts)=>{
      events.push(url);assert.equal(url,"/room");assert.equal(opts.credentials,"same-origin");
      assert.equal(opts.redirect,"error");assert.equal(opts.cache,"no-store");
      if(outcome instanceof Error)throw outcome;
      return new Response(outcome===200?"fixture":"unavailable",
        {status:outcome,headers:{"content-type":"text/html; charset=utf-8"}});
    }
  };
  runInNewContext(await script.text(),ctx);
  assert.equal(scheduled[0].ms,15000);
  await scheduled[0].fn();
  return {events,scheduled,draft,status,button,incomingThread};
}

test("visible update replaces only transcript with same-origin request, preserving draft",async()=>{
  const result=await browser(200);
  assert.deepEqual(result.events,["/room","replaced"]);
  assert.equal(result.draft.value,"Unsent draft");
  assert.equal(result.incomingThread.scrollTop,1200);
  assert.equal(result.scheduled.at(-1).ms,15000);
});
test("hidden room avoids network activity",async()=>{
  const result=await browser(200,true);
  assert.deepEqual(result.events,[]);
  assert.equal(result.scheduled.at(-1).ms,15000);
});
test("expired or revoked session removes stale transcript and stops updates",async()=>{
  for(const code of [401,403]){
    const result=await browser(code);
    assert.deepEqual(result.events,["/room","removed"]);
    assert.equal(result.button.disabled,true);
    assert.match(result.status.textContent,/sign in/i);
    assert.equal(result.scheduled.length,2); // first update and its timeout only
  }
});
test("temporary failure keeps draft and applies bounded retry backoff",async()=>{
  const result=await browser(503);
  assert.deepEqual(result.events,["/room"]);
  assert.equal(result.button.disabled,false);
  assert.match(result.status.textContent,/paused|unavailable/i);
  assert.equal(result.scheduled.at(-1).ms,60000);
});

test("supported browser opens a bounded same-origin stream and refreshes on change", async()=>{
  const script=await createHandler({store:{}})(new Request(env.ORIGIN+"/assets/room-live.js"),env);
  const events=[], timers=[], draft={value:"Draft to preserve"};
  let source, current, next;
  const status={textContent:""};
  const panel={dataset:{live:"true",cursor:"12"},outerHTML:"old",querySelector:()=>null,contains:()=>false,
    replaceWith(p){current=p;events.push("replaced");}};
  next={dataset:{live:"true",cursor:"13"},outerHTML:"new",querySelector:()=>null};
  current=panel;
  const ctx={
    document:{hidden:false,activeElement:null,querySelector(s){return s==="#conversation-panel"?current:status;},importNode(p){return p;},addEventListener(){}},
    DOMParser:class{parseFromString(){return {querySelector:()=>next};}},
    EventSource:class{
      constructor(url){events.push(url);source=this;this.listeners={};}
      addEventListener(n,fn){this.listeners[n]=fn;}
      close(){events.push("closed");}
    },
    navigator:{onLine:true},AbortController,
    setTimeout(fn,ms){timers.push({fn,ms});return timers.length;},clearTimeout(){},
    fetch:async(url)=>{events.push(url);return new Response("fixture",{headers:{"content-type":"text/html"}});}
  };
  runInNewContext(await script.text(),ctx);
  await timers[0].fn();
  assert.equal(events[0],"/room/events?after=12");
  source.listeners.open();
  await source.listeners.refresh({data:"changed"});
  assert.deepEqual(events,["/room/events?after=12","closed","/room","replaced"]);
  assert.equal(draft.value,"Draft to preserve");
  assert.equal(current.dataset.cursor,"13");
  assert.equal(timers.at(-1).ms,1000);
  await timers.at(-1).fn();
  assert.equal(events.at(-1),"/room/events?after=13");
});

test("focused conversation controls defer replacement and use normal polling rather than rapid reconnection",async()=>{
  const script=await createHandler({store:{}})(new Request(env.ORIGIN+"/assets/room-live.js"),env);
  const timers=[],status={textContent:""};let source;
  const panel={dataset:{live:"true",cursor:"12"},outerHTML:"old",querySelector:()=>null,
    contains:()=>true,replaceWith(){throw new Error("Focused panel must not be replaced");}};
  const incoming={dataset:{live:"true",cursor:"13"},outerHTML:"new"};
  const ctx={
    document:{hidden:false,activeElement:{},querySelector:s=>s==="#conversation-panel"?panel:status,addEventListener(){}},
    DOMParser:class{parseFromString(){return {querySelector:()=>incoming};}},
    EventSource:class{constructor(){source=this;this.listeners={};}addEventListener(n,fn){this.listeners[n]=fn;}close(){}},
    navigator:{onLine:true},AbortController,
    setTimeout(fn,ms){timers.push({fn,ms});return timers.length;},clearTimeout(){},
    fetch:async()=>new Response("fixture",{headers:{"content-type":"text/html"}})
  };
  runInNewContext(await script.text(),ctx);
  await timers[0].fn();
  await source.listeners.refresh();
  assert.equal(timers.at(-1).ms,15000);
  assert.match(status.textContent,/new messages/i);
});
