// Local SQLite-backed D1 contract fixture; no cloud resources or network.
import { DatabaseSync } from "node:sqlite";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { RoomStore } from "../rooms_store.mjs";

const schema = readFileSync(new URL("../schema.sql", import.meta.url), "utf8");

class LocalD1 {
  constructor() {
    this.sqlite = new DatabaseSync(":memory:");
    this.sqlite.exec(schema);
  }
  prepare(sql) {
    const stmt = this.sqlite.prepare(sql);
    return {
      bind(...params) {
        assert(params.every(value => typeof value === "string" || Number.isSafeInteger(value)));
        return {
          async first() {
            return stmt.get(...params) ?? null;
          },
          async all() {
            return { success: true, results: stmt.all(...params) };
          },
          async run() {
            return { success: true, meta: { changes: Number(stmt.run(...params).changes) } };
          },
        };
      },
    };
  }
  close() { this.sqlite.close(); }
}

function fixture(t) {
  const db = new LocalD1();
  t.after(() => db.close());
  return { db, store: new RoomStore(db) };
}
const member = { id: 101, login: "room-member" };
const NOW = 1_000_000;
const hash = n => n.toString(16).padStart(64, "0");

test("message rows are plain text, repo-scoped, ordered and cursor-bounded", async t => {
  const { store } = fixture(t);
  const first = await store.appendMessage(7, member, "Hello <label> & 👋", "first", NOW);
  const hidden = await store.appendMessage(8, member, "Separate room", "hidden", NOW+1);
  const second = await store.appendMessage(7, { id: 102, login: "another-member" }, "Second", "second", NOW+2);
  assert.deepEqual(first, { id: first.id, repo_id: 7, author_id: 101, author_name: "room-member",
    body: "Hello <label> & 👋", created_at: NOW, request_id: "first" });
  assert(first.id < hidden.id && hidden.id < second.id);
  assert.deepEqual(await store.readMessages(7), [first, second]);
  assert.deepEqual(await store.readMessages(7, first.id), [second]);
  assert.deepEqual(await store.readMessages(7, 0, 1), [first]);
  assert.deepEqual(await store.readMessages(7, second.id), []);
  assert.deepEqual(await store.readMessages(8), [hidden]);
});

test("latest messages show the most recent bounded window in chronological ID order", async t => {
  const { store } = fixture(t);
  assert.deepEqual(await store.readLatestMessages(7), []);
  const rows = [];
  for (let i = 0; i < 110; i++) {
    rows.push(await store.appendMessage(7, member, "Message " + i, "key-" + i, NOW - i));
    await store.appendMessage(8, member, "Other room " + i, "key-" + i, NOW);
  }
  // IDs, not potentially regressed timestamps, define stable transcript order.
  assert.deepEqual(await store.readLatestMessages(7), rows.slice(-50));
  assert.deepEqual(await store.readLatestMessages(7, 100), rows.slice(-100));
  assert.deepEqual(await store.readLatestMessages(7, 1), rows.slice(-1));
  assert.deepEqual(await store.readLatestMessages(8, 1), await store.readMessages(8, rows.at(-1).id, 1));
  assert.deepEqual(await store.readLatestMessages(9, 1), []);
});

test("latest message pages retain repository, limit and result validation", async t => {
  const { store } = fixture(t);
  for (const bad of [0, -1, true, "7", 1.5, Number.MAX_SAFE_INTEGER+1]) {
    await assert.rejects(store.readLatestMessages(bad));
  }
  for (const bad of [0, 101, 1.5, "50", true]) {
    await assert.rejects(store.readLatestMessages(7, bad));
  }
  const one = await store.appendMessage(7, member, "One", "one", NOW);
  const two = await store.appendMessage(7, member, "Two", "two", NOW);
  const wrongRepo = { ...one, repo_id: 8 };
  const malformed = { ...two, id: true };
  const fixtures = [
    { success: false, results: [two] },
    { success: true, results: null },
    { success: true, results: [two, one, one] },
    { success: true, results: [one, two] },
    { success: true, results: [two, two] },
    { success: true, results: [wrongRepo] },
    { success: true, results: [malformed] },
  ];
  for (const result of fixtures) {
    // Emulate a failing/corrupt database contract, not application behavior.
    const broken = new RoomStore({
      prepare: () => ({ bind: () => ({ all: async () => result }) }),
    });
    await assert.rejects(broken.readLatestMessages(7, 2));
  }
});

test("exact duplicate returns old row, conflicting content rejects, distinct actor/repo independent", async t => {
  const { store } = fixture(t);
  const first = await store.appendMessage(7, member, "Once", "key", NOW);
  const duplicate = await store.appendMessage(7, member, "Once", "key", NOW+1);
  assert.deepEqual(duplicate, first);
  // A renamed member retains the historical label of the existing receipt.
  assert.deepEqual(await store.appendMessage(7, {...member, login: "new-name"}, "Once", "key", NOW+1), first);
  await assert.rejects(store.appendMessage(7, member, "Changed", "key", NOW+1));
  await store.appendMessage(7, { id: 102, login: "other" }, "Different author", "key", NOW);
  await store.appendMessage(8, member, "Different room", "key", NOW);
  assert.equal((await store.readMessages(7)).length, 2);
  assert.equal((await store.readMessages(8)).length, 1);
});

test("message cap is exact, cap retry idempotent, independent repository remains available", async t => {
  const { db, store } = fixture(t);
  const first = await store.appendMessage(7, member, "First", "key", NOW);
  const insert = db.sqlite.prepare("INSERT INTO room_messages(repo_id,author_id,author_name,body,created_at,request_id) VALUES(?,?,?,?,?,?)");
  db.sqlite.exec("BEGIN");
  for (let i=1; i<9_999; i++) insert.run(7, 101, "room-member", "fixture", NOW, "key-"+i);
  db.sqlite.exec("COMMIT");
  // Last slot: two asynchronous callers cannot produce two new rows.
  const outcomes = await Promise.allSettled([
    store.appendMessage(7, member, "Penultimate", "last-one", NOW),
    store.appendMessage(7, member, "Last", "last-two", NOW),
  ]);
  assert.equal(outcomes.filter(r => r.status === "fulfilled").length, 1);
  assert.equal(db.sqlite.prepare("SELECT count(*) AS n FROM room_messages WHERE repo_id=?").get(7).n, 10_000);
  assert.deepEqual(await store.appendMessage(7, member, "First", "key", NOW+1), first);
  await assert.rejects(store.appendMessage(7, member, "Extra", "extra", NOW));
  await store.appendMessage(8, member, "Independent", "key", NOW);
  assert.equal((await store.readMessages(8)).length, 1);
});

test("message input bounds include UTF-8, safe IDs and cursor", async t => {
  const { store } = fixture(t);
  for (const bad of [0, -1, true, "7", 1.5, Number.MAX_SAFE_INTEGER+1])
    await assert.rejects(store.readMessages(bad));
  for (const bad of [-1, true, "0", 0.5, Number.MAX_SAFE_INTEGER+1])
    await assert.rejects(store.readMessages(7, bad));
  for (const bad of [0, 101, 1.5, "50", true])
    await assert.rejects(store.readMessages(7, 0, bad));
  for (const bad of ["", " ", "\u0000", "\ud800", "x".repeat(16_385), "é".repeat(8_193)])
    await assert.rejects(store.appendMessage(7, member, bad, "key", NOW));
  for (const bad of ["", " x", "x ", "\u0000", "\ud800", "x".repeat(129), "é".repeat(65)])
    await assert.rejects(store.appendMessage(7, member, "text", bad, NOW));
  for (const bad of [null, { id: true, login: "ok" }, { id: 1, login: "-invalid" }, { id: 1, login: "valid\n" }, { id: 1, login: "a".repeat(40) }])
    await assert.rejects(store.appendMessage(7, bad, "text", "key", NOW));
  const full = await store.appendMessage(7, member, "é".repeat(8_192), "é".repeat(64), NOW);
  assert.equal(new TextEncoder().encode(full.body).length, 16_384);
  assert.equal(new TextEncoder().encode(full.request_id).length, 128);
});

test("pending digests are one-use, expiry is exclusive and expired consume deletes", async t => {
  const { db, store } = fixture(t);
  const state = hash(1);
  assert.equal(await store.beginState(state,NOW+1000,NOW), true);
  assert.equal(await store.beginState(state,NOW+2000,NOW), false);
  assert.deepEqual(await Promise.all([store.consumeState(state,NOW+1), store.consumeState(state,NOW+1)]), [true,false]);
  assert.equal(await store.consumeState(state,NOW+1), false);
  const expired = hash(2);
  assert.equal(await store.beginState(expired,NOW+10,NOW),true);
  assert.equal(await store.consumeState(expired,NOW+10),false);
  assert.equal(await store.consumeState(expired,NOW+9),false);
  assert.deepEqual(db.sqlite.prepare("PRAGMA table_info(oauth_states)").all().map(row => row.name),
                   ["state_hash","expires_ms"]);
});

test("state and session caps prune expired entries and refusal does not extend lifetime", async t => {
  const { db, store } = fixture(t);
  for (let i=1; i<=100; i++) {
    assert.equal(await store.beginState(hash(i),NOW+10,NOW),true);
    assert.equal(await store.beginSession(hash(i),NOW+20,NOW),true);
  }
  assert.equal(await store.beginState(hash(101),NOW+10,NOW),false);
  assert.equal(await store.beginSession(hash(101),NOW+20,NOW),false);
  assert.equal(await store.beginState(hash(1),NOW+100,NOW),false);
  assert.equal(await store.beginSession(hash(1),NOW+100,NOW),false);
  assert.equal(await store.beginState(hash(101),NOW+100,NOW+10),true);
  assert.equal(await store.beginSession(hash(101),NOW+100,NOW+20),true);
  assert.equal(db.sqlite.prepare("SELECT count(*) AS n FROM oauth_states").get().n,1);
  assert.equal(db.sqlite.prepare("SELECT count(*) AS n FROM active_sessions").get().n,1);
});

test("session hashes are active until expiry or logout, independent from pending state", async t => {
  const { db, store } = fixture(t);
  const session = hash(1);
  assert.equal(await store.beginSession(session,NOW+100,NOW),true);
  assert.equal(await store.beginSession(session,NOW+500,NOW),false);
  assert.equal(await store.beginState(session,NOW+100,NOW),true);
  assert.equal(await store.consumeState(session,NOW+1),true);
  assert.equal(await store.activeSession(session,NOW+99),true);
  assert.equal(await store.activeSession(session,NOW+100),false);
  assert.equal(await store.activeSession(session,NOW+99),false);
  const next = hash(2);
  assert.equal(await store.beginSession(next,NOW+100,NOW),true);
  await store.revokeSession(next);
  await store.revokeSession(next);
  assert.equal(await store.activeSession(next,NOW+1),false);
  assert.deepEqual(db.sqlite.prepare("PRAGMA table_info(active_sessions)").all().map(row => row.name),
                   ["session_hash","expires_ms"]);
});

test("digest records require bounded canonical hashes and times", async t => {
  const { store } = fixture(t);
  for (const invalid of ["plain", "A".repeat(64), "a".repeat(63), true, null]) {
    await assert.rejects(store.beginState(invalid,NOW+100,NOW));
    await assert.rejects(store.beginSession(invalid,NOW+100,NOW));
    assert.equal(await store.consumeState(invalid,NOW),false);
    assert.equal(await store.activeSession(invalid,NOW),false);
  }
  for (const expiry of [NOW, NOW-1, Infinity, NOW+300_001]) {
    await assert.rejects(store.beginState(hash(1),expiry,NOW));
  }
  await assert.rejects(store.beginSession(hash(1),NOW+86_400_001,NOW));
  await assert.rejects(store.beginState(hash(1),NOW+100,NaN));
});

test("room signal queries only the latest identifier for its own repository", async t=>{
  const {store}=fixture(t);
  assert.equal(await store.readLatestCursor(7),0);
  const one=await store.appendMessage(7,member,"Fixture one","first",NOW);
  await store.appendMessage(8,member,"Other repo","other",NOW);
  const two=await store.appendMessage(7,member,"Fixture two","second",NOW);
  assert.equal(await store.readLatestCursor(7),two.id);
  assert.ok(await store.readLatestCursor(8)>one.id);
  assert.equal(await store.readLatestCursor(9),0);
  await assert.rejects(store.readLatestCursor(-1));
  const broken=new RoomStore({prepare(sql){
    assert.match(sql,/SELECT repo_id,id FROM room_messages/);
    assert.doesNotMatch(sql,/body|author_id|request_id/);
    return {bind:()=>({first:async()=>({repo_id:8,id:1})})};
  }});
  await assert.rejects(broken.readLatestCursor(7));
});
