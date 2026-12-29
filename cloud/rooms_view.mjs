// Pure presentation for the single authorized human chat room.
// The caller must authenticate and authorize the viewer, validate CSRF, and
// supply only permitted messages. These functions return HTML and perform no
// network requests, task dispatch, authentication or other side effects.

const MAX_PAGE = 100;
const MAX_BODY_BYTES = 16384;
const encoder = new TextEncoder();
const friendlyTime = new Intl.DateTimeFormat("en-GB", {
  day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  hourCycle: "h23", timeZone: "UTC",
});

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
  color-scheme: light dark; --ink: #172a25; --muted: #526761; --line: #d7e2de;
  --accent: #14624d; --panel: #fff; --page: #f1f6f4; --own: #e6f4eb;
  --own-border: #9bc6ae; --badge: #dfeee7; --button-text: #fff;
  background: var(--page); color: var(--ink);
  font: 16px/1.5 system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
}
@media (prefers-color-scheme: dark) {
  :root { --ink: #e8f3ed; --muted: #b3c6bc; --line: #344a40; --accent: #a4e7c7;
    --panel: #192820; --page: #101b15; --own: #243e30; --own-border: #456d57;
    --badge: #233b2d; --button-text: #102319; }
}
* { box-sizing: border-box; }
body { margin: 0; }
.shell {
  max-width: 880px; margin: auto; padding: max(1.5rem, env(safe-area-inset-top))
  max(1rem, env(safe-area-inset-right)) max(1.5rem, env(safe-area-inset-bottom))
  max(1rem, env(safe-area-inset-left));
}
h1, h2, p { margin: 0; }
h1 { font-size: clamp(1.6rem, 5vw, 2.2rem); line-height: 1.2; }
h2 { font-size: 1.14rem; }
.top { display: flex; flex-wrap: wrap; align-items: center; gap: .75rem; }
.badge { color: var(--accent); background: var(--badge); padding: .25rem .7rem;
  border-radius: 999px; font-weight: 650; font-size: .8rem; }
.note, .meta { color: var(--muted); overflow-wrap: anywhere; }
.note { margin: .75rem 0 1.1rem; }
.meta { font-size: .84rem; }
.panel { background: var(--panel); border: 1px solid var(--line); padding: 1.25rem;
  border-radius: 1rem; min-width: 0; box-shadow: 0 2px 12px #0c2d1410; }
.panel + .panel { margin-top: 1rem; }
.sr-only { position: absolute; width: 1px; height: 1px; padding: 0; overflow: hidden;
  clip-path: inset(50%); white-space: nowrap; border: 0; }
.room-shell {
  max-width: none; width: 100%; height: 100vh; height: 100dvh; min-height: 0;
  margin: 0; padding: env(safe-area-inset-top) env(safe-area-inset-right)
    env(safe-area-inset-bottom) env(safe-area-inset-left);
  display: flex; flex-direction: column; overflow: hidden;
}
.chat-header { flex: none; display: flex; align-items: center; justify-content: space-between;
  gap: .6rem 1rem; padding: .7rem clamp(.75rem, 3vw, 1.5rem); border-bottom: 1px solid var(--line);
  background: var(--panel); min-width: 0; }
.chat-title { min-width: 0; display: flex; align-items: center; gap: .55rem; flex-wrap: wrap; }
.chat-title h1 { font-size: clamp(1rem, 2.5vw, 1.25rem); font-weight: 700; overflow-wrap: anywhere; }
.member-bar { display: flex; align-items: center; gap: .65rem; min-width: 0; }
.member-bar p { font-size: .85rem; text-align: right; min-width: 0; overflow-wrap: anywhere; }
.member-bar .kind { display: block; }
.member-bar form { flex: none; }
.chat-main { flex: 1 1 0; display: flex; flex-direction: column; min-height: 0; min-width: 0; }
#live-status { flex: none; margin: 0 auto; padding: .35rem .75rem; width: min(100%, 54rem);
  min-height: 1.4em; text-align: center; font-size: .75rem; }
#conversation-panel { flex: 1 1 0; display: flex; flex-direction: column; min-height: 0;
  min-width: 0; overflow: hidden; padding: 0; background: transparent; border: 0;
  border-radius: 0; box-shadow: none; }
.conversation-head { flex: none; display: flex; justify-content: space-between; align-items: baseline;
  gap: .5rem; flex-wrap: wrap; width: min(100%, 54rem); margin: 0 auto;
  padding: .25rem 1rem; }
.conversation-head h2 { font-size: 1rem; }
.thread { flex: 1 1 0; min-height: 0; width: 100%; list-style: none; padding: 1rem max(1rem, calc((100% - 48rem) / 2));
  margin: 0; display: flex; flex-direction: column; gap: 1rem;
  overflow-y: auto; overscroll-behavior-y: contain; scrollbar-gutter: stable; }
.empty-chat { flex: 1 1 0; min-height: 0; overflow: auto; display: grid; place-items: center;
  text-align: center; color: var(--muted); padding: .5rem 1rem; }
.message { flex: none; align-self: flex-start; width: fit-content; max-width: min(88%, 44rem);
  min-width: 0; background: var(--panel); border: 1px solid var(--line); border-radius: 1.15rem 1.15rem 1.15rem .35rem;
  padding: .7rem .9rem; }
.message.mine { align-self: flex-end; background: var(--own); border-color: var(--own-border);
  border-radius: 1.15rem 1.15rem .35rem 1.15rem; }
.author { font-weight: 650; font-size: .88rem; overflow-wrap: anywhere; }
.kind { color: var(--muted); font-size: .75rem; font-weight: 500; }
.body { white-space: pre-wrap; overflow-wrap: anywhere; margin: .35rem 0; }
.message .meta { font-size: .72rem; text-align: right; }
.page-links { flex: none; display: flex; justify-content: center; align-items: baseline;
  gap: .75rem; flex-wrap: wrap; width: min(100%, 54rem); margin: 0 auto; padding: .25rem 1rem .5rem;
  font-size: .8rem; }
a { color: var(--accent); font-weight: 600; }
.action, button { border: 0; border-radius: .7rem; padding: .65rem 1rem; min-height: 44px;
  font: inherit; font-weight: 650; background: var(--accent); color: var(--button-text); cursor: pointer;
  display: inline-flex; align-items: center; justify-content: center; text-decoration: none; }
.logout { background: var(--badge); color: var(--ink); font-size: .85rem; white-space: nowrap; }
a:focus-visible, button:focus-visible, textarea:focus-visible, .thread:focus-visible {
  outline: 3px solid var(--accent); outline-offset: -2px; }
button:disabled { opacity: .55; cursor: not-allowed; }
.composer-panel { flex: none; width: min(100%, 54rem); padding: .5rem 1rem .35rem; margin: auto auto 0;
  background: var(--page); }
.compose { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: .35rem .5rem;
  align-items: end; padding: .5rem; border: 1px solid var(--line); background: var(--panel);
  border-radius: 1.4rem; box-shadow: 0 3px 16px #00000012; }
.compose textarea { grid-column: 1; grid-row: 1; width: 100%; margin: 0; min-width: 0;
  font: inherit; color: inherit; min-height: 3rem; max-height: min(8rem, 24vh); resize: vertical;
  background: var(--panel); border: 0; border-radius: .8rem; padding: .55rem .65rem;
  overflow-wrap: anywhere; }
.compose textarea::placeholder { color: var(--muted); opacity: 1; }
.compose button { grid-column: 2; grid-row: 1; min-width: 6.75rem; font-size: .85rem;
  padding: .5rem .75rem; border-radius: 1rem; }
#compose-note { grid-column: 1 / -1; grid-row: 2; text-align: center; padding: 0 .45rem;
  font-size: .72rem; }
footer { margin-top: 1rem; color: var(--muted); font-size: .85rem; }
.room-shell footer { flex: none; margin: 0; padding: 0 .6rem .4rem; text-align: center;
  font-size: .7rem; }
@media (max-width: 520px) {
  .shell:not(.room-shell) .panel { padding: .9rem; }
  .chat-header { align-items: flex-start; gap: .35rem .6rem; padding: .5rem .7rem; }
  .chat-title { flex: 1 1 9rem; gap: .25rem; }
  .chat-title .badge { font-size: .7rem; padding: .15rem .4rem; }
  .member-bar { flex: 0 1 auto; gap: .35rem; }
  .member-bar p { font-size: .75rem; }
  .logout { padding: .45rem .6rem; }
  .thread { padding: .6rem .7rem; gap: .7rem; }
  .message { max-width: 92%; padding: .65rem .75rem; }
  .composer-panel { padding: .4rem .6rem .25rem; }
  .conversation-head { padding: .15rem .7rem; }
}
@media (max-height: 420px) {
  .chat-title .badge, .room-shell footer { display: none; }
  .chat-header { padding-top: .25rem; padding-bottom: .25rem; }
  .thread { padding-top: .3rem; padding-bottom: .3rem; }
  .compose textarea { min-height: 2.5rem; }
  .conversation-head, .page-links { padding-top: 0; padding-bottom: .15rem; }
}
@media (max-height: 300px) {
  .room-shell { height: auto; min-height: 300px; overflow: visible; }
  #conversation-panel { min-height: 5rem; }
}
`;

function document(body, live = false, room = false) {
  return '<!doctype html><html lang="en"><head><meta charset="utf-8">' +
    '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content">' +
    '<meta name="robots" content="noindex,nofollow">' +
    '<title>Simple-MCP collaboration room</title><style>' + CSS +
    '</style>' + (live ? '<script defer src="/assets/room-live.js"></script>' : '') +
    '</head><body><div class="shell' + (room ? ' room-shell' : '') + '">' + body +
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

export function renderRoom({ member, messages, csrf, requestId, after, hasMore, pageLimit = MAX_PAGE, latest = false }) {
  if (!member || typeof member !== "object" ||
      !Number.isSafeInteger(pageLimit) || pageLimit < 1 || pageLimit > MAX_PAGE || !Array.isArray(messages) || messages.length > pageLimit || typeof hasMore !== "boolean" || typeof latest !== "boolean" ||
      (latest && (after !== 0 || hasMore))) {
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
      '<p class="body">' + body + '</p><p class="meta"><time datetime="' + created + '">' +
      friendlyTime.format(new Date(created)) + ' UTC</time></p></article></li>';
  });
  if (hasMore && !rows.length) throw new TypeError("A continuation requires a message cursor");
  const transcript = rows.length
    ? '<ol class="thread" tabindex="0" aria-label="Conversation messages">' + rows.join("") + '</ol>'
    : (latest ? '<p class="empty-chat">No messages yet. Start the conversation below.</p>' : '<p class="empty-chat">No messages on this page.</p>');
  const more = latest ? '<a href="/room?after=0">Browse full history</a>' : hasMore
    ? '<a href="/room?after=' + nextCursor + '">More messages</a>'
    : '<span class="meta">No further messages on this page.</span>';
  return document('<header class="chat-header"><div class="chat-title"><h1>Simple-MCP room</h1>' +
    '<span class="badge">Chat only</span></div><div class="member-bar"><p>Signed in as <strong>' + login +
    '</strong> <span class="kind">Human member · ' + role + '</span></p>' +
    '<form action="/auth/logout" method="post"><input type="hidden" name="csrf" value="' +
    token + '"><button class="logout" type="submit">Sign out</button></form></div></header>' +
    '<main class="chat-main">' +
    '<p id="live-status" class="meta" role="status">' +
    (latest ? 'Latest conversation. Use Latest messages to refresh.' : 'Browsing message history.') + '</p>' +
    '<section id="conversation-panel" class="panel"' + (latest ? ' data-live="true" data-cursor="' + nextCursor + '"' : '') +
    ' aria-labelledby="conversation-heading"><div class="conversation-head"><h2 id="conversation-heading">Conversation</h2>' +
    '<p class="meta">' + (latest ? rows.length + ' recent ' + (rows.length === 1 ? 'message' : 'messages') :
    rows.length + ' messages on this page · After cursor: ' + cursor + ' · Page limit: ' + pageLimit) +
    '</p></div>' + transcript +
    '<nav class="page-links" aria-label="Conversation pages"><a href="/room">Latest messages</a>' + more +
    '</nav></section><section class="composer-panel" aria-labelledby="compose-heading"><h2 id="compose-heading" class="sr-only">Send a message</h2>' +
    '<form class="compose" action="/room/post" method="post"><input type="hidden" name="csrf" value="' +
    token + '"><input type="hidden" name="request_id" value="' + request +
    '"><label class="sr-only" for="message-body">Message</label>' +
    '<textarea id="message-body" name="body" rows="2" placeholder="Message the room" maxlength="' + MAX_BODY_BYTES +
    '" aria-describedby="compose-note" required></textarea>' +
    '<p class="meta" id="compose-note">Text only, visible to the room. No automated task execution.</p>' +
    '<button type="submit">Send message</button></form></section></main>', latest, true);
}
