import { test } from "node:test";
import assert from "node:assert/strict";
import { renderLogin, renderRoom } from "./rooms_view.mjs";

const fixture = {
  member: { id: 1, login: "bi", role: "member" },
  messages: [
    { id: 1, author_id: 2, author_name: "Heidi", body: "First\nline", created_at: "2026-12-29T12:00:00Z" },
    { id: 2, author_id: 1, author_name: "bi", body: "Second", created_at: "2026-12-29T12:01:00Z" },
  ],
  csrf: "test-csrf", requestId: "test-request", after: 0, hasMore: false,
};

test("login uses only the local GitHub start path", () => {
  const html = renderLogin();
  assert.match(html, /href="\/auth\/github\/start"/);
  assert.match(html, /Simple-MCP/);
  assert.match(html, /Chat only/i);
  assert.doesNotMatch(html, /<script|<iframe|<img|<link|https?:\/\//i);
  assert.doesNotMatch(html, /<form/);
});

test("one room displays only supplied chronology and local chat/logout forms", () => {
  const html = renderRoom(fixture);
  assert.ok(html.indexOf("First\nline") < html.indexOf("Second"));
  assert.match(html, /Heidi/);
  assert.match(html, /Human member/);
  assert.match(html, /2026-12-29T12:00:00Z/);
  assert.match(html, /action="\/room\/post" method="post"/);
  assert.match(html, /action="\/auth\/logout" method="post"/);
  assert.match(html, /name="body"/);
  assert.match(html, /name="csrf" value="test-csrf"/);
  assert.match(html, /name="request_id" value="test-request"/);
  assert.match(html, /href="\/room"/);
  assert.match(html, /width=device-width/);
  assert.match(html, /white-space:\s*pre-wrap/);
  assert.doesNotMatch(html, /<script|<iframe|<img|<link|https?:\/\//i);
  assert.doesNotMatch(html, /href="(?!\/room(?:\?|"))/);
});

test("untrusted body, author, member, time and tokens are escaped as plain text", () => {
  const bad = '<b>" &';
  const html = renderRoom({
    ...fixture,
    member: { id: 1, login: bad, role: bad, private: "must-not-leak" },
    messages: [{ id: 1, author_id: 1, author_name: bad, body: bad, created_at: "2026-12-29T12:00:00Z", extra: "private-message" }],
    csrf: bad, requestId: bad,
  });
  assert.doesNotMatch(html, /<b>" &|must-not-leak|private-message/);
  assert.match(html, /&lt;b&gt;&quot; &amp;/);
  assert.ok(html.includes('value="&lt;b&gt;&quot; &amp;"'));
});

test("continuation is local, cursor tied to last supplied message", () => {
  const html = renderRoom({ ...fixture, after: 0, hasMore: true });
  assert.match(html, /More messages/);
  assert.match(html, /href="\/room\?after=2"/);
  const later = renderRoom({ ...fixture, after: 2, messages: [] });
  assert.match(later, /No messages on this page/);
  assert.match(later, /After cursor: 2/);
  assert.doesNotMatch(later, /First\nline|Second/);
});

test("numeric milliseconds and valid ISO times are shown without invention", () => {
  const epoch = Date.UTC(2026, 11, 29, 12, 0, 0);
  const html = renderRoom({ ...fixture, messages: [{
    ...fixture.messages[0], created_at: epoch,
  }, { ...fixture.messages[1], created_at: "2026-12-29T13:00:00+01:00" }] });
  assert.match(html, /2026-12-29T12:00:00\.000Z/);
  assert.ok(html.includes("2026-12-29T13:00:00+01:00"));
  for (const created_at of [0, -1, true, 1.5, Number.MAX_SAFE_INTEGER,
                            "2026-02-30T12:00:00Z", "not-a-date", "<b>", "2026-12-29"]) {
    assert.throws(() => renderRoom({ ...fixture, messages: [{ ...fixture.messages[0], created_at }] }));
  }
});

test("invalid and oversized pages fail closed", () => {
  const invalid = [
    { ...fixture, after: -1 }, { ...fixture, after: true },
    { ...fixture, hasMore: 1 }, { ...fixture, messages: [], hasMore: true },
    { ...fixture, messages: [...fixture.messages].reverse() },
    { ...fixture, messages: [...fixture.messages, fixture.messages[1]] },
    { ...fixture, after: 2 }, { ...fixture, csrf: "" },
    { ...fixture, requestId: "x".repeat(129) },
    { ...fixture, member: { ...fixture.member, id: 0 } },
    { ...fixture, messages: Array.from({ length: 101 }, (_, i) => ({ ...fixture.messages[0], id: i + 1 })) },
  ];
  for (const value of invalid) assert.throws(() => renderRoom(value));
});
