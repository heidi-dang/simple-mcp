// Pure presentation for the single authorized human chat room.
// The caller must authenticate and authorize the viewer, validate CSRF, and
// supply only permitted messages. These functions return HTML and perform no
// network requests, task dispatch, authentication or other side effects.

const MAX_PAGE = 100;
const MAX_BODY_BYTES = 16384;
const encoder = new TextEncoder();

function integer(value, minimum = 1) {
  if (!Number.isSafeInteger(value) || value < minimum) {
    throw new TypeError("Expected bounded integer identity or cursor");
  }
  return value;
}

function plain(value, maxBytes, multiline = false) {
  if (typeof value !== "string" || !value.trim() ||
      encoder.encode(value).length > maxBytes ||
      (multiline ? /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/ : /[\x00-\x1f\x7f]/).test(value)) {
    throw new TypeError("Expected bounded plain text");
  }
  return value.replace(/[&<>"']/g, character => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[character]);
}

function timestamp(value) {
  if (typeof value === "number") {
    integer(value);
    const date = new Date(value);
    if (!Number.isFinite(date.getTime())) throw new TypeError("Timestamp outside supported range");
    return date.toISOString();
  }
  if (typeof value !== "string" || value.length > 64) throw new TypeError("Expected ISO timestamp");
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,9})?(Z|[+-](\d{2}):(\d{2}))$/.exec(value);
  if (!match || !Number.isFinite(Date.parse(value))) throw new TypeError("Invalid ISO timestamp");
  const [, year, month, day, hour, minute, second, zone, zoneHour, zoneMinute] = match;
  const y = Number(year), m = Number(month), d = Number(day);
  const leap = y % 4 === 0 && (y % 100 !== 0 || y % 400 === 0);
  const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  if (m < 1 || m > 12 || d < 1 || d > days[m - 1] ||
      Number(hour) > 23 || Number(minute) > 59 || Number(second) > 59 ||
      (zone !== "Z" && (Number(zoneHour) > 23 || Number(zoneMinute) > 59))) {
    throw new TypeError("Invalid ISO timestamp");
  }
  return plain(value, 64);
}

const CSS = `
:root {
  color-scheme: light; --ink: #192a27; --muted: #536660; --line: #d7e2de;
  --accent: #14624d; --panel: #fff; background: #f1f6f4; color: var(--ink);
  font: 16px/1.5 system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
}
* { box-sizing: border-box; }
body { margin: 0; }
.shell {
  max-width: 800px; margin: auto; padding: max(1rem, env(safe-area-inset-top))
  max(1rem, env(safe-area-inset-right)) max(1.5rem, env(safe-area-inset-bottom))
  max(1rem, env(safe-area-inset-left));
}
h1, h2, p { margin: 0; }
h1 { font-size: clamp(1.6rem, 5vw, 2.2rem); line-height: 1.2; }
h2 { font-size: 1.14rem; }
.top { display: flex; flex-wrap: wrap; align-items: center; gap: .75rem; }
.badge { color: var(--accent); background: #dfeee7; padding: .25rem .7rem;
  border-radius: 999px; font-weight: 650; font-size: .8rem; }
.note, .meta { color: var(--muted); overflow-wrap: anywhere; }
.note { margin: .75rem 0 1.1rem; }
.meta { font-size: .84rem; }
.panel { background: var(--panel); border: 1px solid var(--line); padding: 1.25rem;
  border-radius: 1rem; min-width: 0; }
.panel + .panel { margin-top: 1rem; }
.member-bar { display: flex; align-items: center; flex-wrap: wrap; justify-content: space-between;
  gap: .75rem; margin-bottom: 1rem; }
.thread { list-style: none; padding: 0; margin: 1rem 0; display: grid; gap: .75rem; }
.message { border: 1px solid var(--line); border-radius: .8rem; padding: .9rem; min-width: 0; }
.message.mine { background: #eef7f2; border-color: #a6c9b7; }
.author { font-weight: 650; overflow-wrap: anywhere; }
.kind { color: var(--muted); font-size: .8rem; font-weight: 500; }
.body { white-space: pre-wrap; overflow-wrap: anywhere; margin: .45rem 0; }
.page-links { display: flex; gap: .75rem; flex-wrap: wrap; margin-top: .75rem; }
a { color: var(--accent); font-weight: 600; }
.action, button { border: 0; border-radius: .65rem; padding: .65rem 1rem; min-height: 44px;
  font: inherit; font-weight: 650; background: var(--accent); color: #fff; cursor: pointer;
  display: inline-flex; align-items: center; text-decoration: none; }
.logout { background: #e5eee8; color: var(--ink); }
a:focus-visible, button:focus-visible, textarea:focus-visible { outline: 3px solid var(--accent); outline-offset: 3px; }
.compose { display: grid; gap: .65rem; }
.compose label { font-weight: 650; }
textarea { width: 100%; font: inherit; color: inherit; min-height: 7rem; resize: vertical;
  border: 1px solid #799087; border-radius: .65rem; padding: .7rem; overflow-wrap: anywhere; }
footer { margin-top: 1rem; color: var(--muted); font-size: .85rem; }
@media (max-width: 520px) { .panel { padding: .9rem; } .member-bar { align-items: flex-start; } }
`;

function document(body) {
  return '<!doctype html><html lang="en"><head><meta charset="utf-8">' +
    '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">' +
    '<meta name="robots" content="noindex,nofollow">' +
    '<title>Simple-MCP collaboration room</title><style>' + CSS +
    '</style></head><body><div class="shell">' + body +
    '<footer>Chat only · no automated task execution</footer></div></body></html>';
}

const heading = '<header class="top"><h1>Simple-MCP collaboration room</h1>' +
  '<span class="badge">Chat only</span></header>';

export function renderLogin() {
  return document(heading +
    '<p class="note">A private room for authorized human members.</p>' +
    '<main class="panel"><h2>Sign in</h2><p class="note">Continue with GitHub to access the room. ' +
    'Only authorized members may participate.</p>' +
    '<a class="action" href="/auth/github/start">Sign in with GitHub</a></main>');
}

export function renderRoom({ member, messages, csrf, requestId, after, hasMore, pageLimit = MAX_PAGE }) {
  if (!member || typeof member !== "object" ||
      !Number.isSafeInteger(pageLimit) || pageLimit < 1 || pageLimit > MAX_PAGE || !Array.isArray(messages) || messages.length > pageLimit || typeof hasMore !== "boolean") {
    throw new TypeError("Expected an authorized member and bounded message page");
  }
  const memberId = integer(member.id);
  const login = plain(member.login, 128);
  const role = plain(member.role, 128);
  const token = plain(csrf, 256);
  const request = plain(requestId, 128);
  const cursor = integer(after, 0);
  let nextCursor = cursor;
  const rows = messages.map(message => {
    const id = integer(message.id);
    if (id <= nextCursor) throw new TypeError("Message IDs must increase after the page cursor");
    nextCursor = id;
    const own = integer(message.author_id) === memberId;
    const author = plain(message.author_name, 128);
    const body = plain(message.body, MAX_BODY_BYTES, true);
    const created = timestamp(message.created_at);
    return '<li class="message' + (own ? ' mine' : '') + '"><article>' +
      '<p class="author">' + author + (own ? ' · You' : '') +
      ' <span class="kind">Human member</span></p>' +
      '<p class="body">' + body + '</p><p class="meta">' + created + '</p></article></li>';
  });
  if (hasMore && !rows.length) throw new TypeError("A continuation requires a message cursor");
  const transcript = rows.length
    ? '<ol class="thread" aria-label="Conversation messages">' + rows.join("") + '</ol>'
    : '<p class="note">No messages on this page.</p>';
  const more = hasMore
    ? '<a href="/room?after=' + nextCursor + '">More messages</a>'
    : '<span class="meta">No further messages on this page.</span>';
  return document(heading +
    '<p class="note">Share a conversation with other authorized human members.</p>' +
    '<main><div class="member-bar"><p>Signed in as <strong>' + login +
    '</strong> <span class="kind">Human member · ' + role + '</span></p>' +
    '<form action="/auth/logout" method="post"><input type="hidden" name="csrf" value="' +
    token + '"><button class="logout" type="submit">Sign out</button></form></div>' +
    '<section class="panel" aria-labelledby="conversation-heading"><h2 id="conversation-heading">Conversation</h2>' +
    '<p class="meta">' + rows.length + ' messages on this page · After cursor: ' + cursor +
    ' · Page limit: ' + pageLimit + '</p>' + transcript +
    '<nav class="page-links" aria-label="Conversation pages"><a href="/room">Refresh from start</a>' + more +
    '</nav></section><section class="panel" aria-labelledby="compose-heading"><h2 id="compose-heading">Send a message</h2>' +
    '<form class="compose" action="/room/post" method="post"><input type="hidden" name="csrf" value="' +
    token + '"><input type="hidden" name="request_id" value="' + request +
    '"><label for="message-body">Message</label>' +
    '<textarea id="message-body" name="body" rows="4" maxlength="' + MAX_BODY_BYTES +
    '" aria-describedby="compose-note" required></textarea>' +
    '<p class="meta" id="compose-note">Text only, visible to the room. No automated task execution.</p>' +
    '<button type="submit">Send message</button></form></section></main>');
}
