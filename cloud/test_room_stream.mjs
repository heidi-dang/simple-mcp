import {test} from "node:test";
import assert from "node:assert/strict";
import {createRoomEventStream} from "./room_stream.mjs";

function sample(cursors,active=()=>true) {
  let reads=0, waits=0;
  const stream=createRoomEventStream({after:12,
    readCursor:async()=>cursors[Math.min(reads++,cursors.length-1)],
    isActive:async()=>active(),
    wait:async(ms)=>{assert.equal(ms,2500);waits++;}
  });
  return {stream,counts:()=>({reads,waits})};
}
test("bounded stream checks for change then emits a fixed notification and closes",async()=>{
  const s=sample([12,12,13]);
  const body=await new Response(s.stream).text();
  assert.match(body,/event: refresh\ndata: changed\n\n$/);
  assert.doesNotMatch(body,/\b13\b/);
  assert.deepEqual(s.counts(),{reads:3,waits:2});
});
test("idle stream is bounded and prompts ordinary session revalidation",async()=>{
  const s=sample([12]);
  assert.match(await new Response(s.stream).text(),/event: check\ndata: verify\n\n$/);
  assert.deepEqual(s.counts(),{reads:6,waits:5});
});
test("inactive session never reads room cursor",async()=>{
  const s=sample([13],()=>false);
  assert.match(await new Response(s.stream).text(),/event: check\ndata: verify\n\n$/);
  assert.deepEqual(s.counts(),{reads:0,waits:0});
});
test("cancellation prevents further work after pending delay",async()=>{
  let reads=0,release;
  const stream=createRoomEventStream({after:12,readCursor:async()=>{reads++;return 12;},
    isActive:async()=>true,wait:()=>new Promise(resolve=>{release=resolve;})});
  const reader=stream.getReader();
  await reader.read(); // ready comment
  await reader.read(); // first check's heartbeat
  while(!release) await new Promise(resolve=>setImmediate(resolve));
  await reader.cancel();
  release();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(reads,1);
});
