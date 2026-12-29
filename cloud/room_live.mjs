// Fixed first-party browser behavior. Only the visible latest transcript is
// refreshed; native forms, unsent drafts and session boundaries remain intact.
export const ROOM_LIVE_SCRIPT = String.raw`
(() => {
  "use strict";
  const status = document.querySelector("#live-status");
  const initial = document.querySelector("#conversation-panel");
  if (!status || !initial || initial.dataset.live !== "true") return;
  const thread = initial.querySelector(".thread");
  if (thread) thread.scrollTop = thread.scrollHeight;
  const NORMAL = 15000, BACKOFF = 60000;
  let stopped = false, streamFailed = false, activeStream = null;
  let timer = null, streamTimer = null, updating = false;
  function supportsStream(panel) {
    const cursor=panel?.dataset.cursor;
    return !streamFailed && typeof EventSource==="function" &&
      typeof cursor==="string" && /^(0|[1-9]\d{0,15})$/.test(cursor) &&
      Number.isSafeInteger(Number(cursor));
  }
  function schedule(delay, watch=false) {
    clearTimeout(timer);
    if (!stopped) timer=setTimeout(watch ? openWatch : update, delay);
  }
  function closeWatch() {
    if(activeStream) activeStream.close();
    activeStream=null;
    clearTimeout(streamTimer);
  }
  async function openWatch() {
    if(stopped||updating||activeStream)return;
    const panel=document.querySelector("#conversation-panel");
    if(!panel||panel.dataset.live!=="true")return;
    if(document.hidden||!navigator.onLine){schedule(NORMAL,true);return;}
    if(!supportsStream(panel)){schedule(NORMAL);return;}
    let source;
    try {
      source=new EventSource("/room/events?after="+panel.dataset.cursor);
      activeStream=source;
      const finish=async(failed)=>{
        if(activeStream!==source)return;
        closeWatch();
        if(failed)streamFailed=true;
        await update();
      };
      source.addEventListener("open",()=>{if(activeStream===source)status.textContent="Live · connected";});
      source.addEventListener("refresh",()=>finish(false));
      source.addEventListener("check",()=>finish(false));
      source.addEventListener("error",()=>finish(true));
      // The server intentionally closes each short stream. Do not depend on
      // unlimited browser reconnects if a proxy stalls it.
      streamTimer=setTimeout(()=>finish(true),20000);
    }catch{
      closeWatch();streamFailed=true;await update();
    }
  }
  function deny(panel) {
    stopped = true;
    closeWatch();
    clearTimeout(timer);
    panel.remove();
    const compose = document.querySelector(".compose");
    if (compose) {
      for (const button of compose.querySelectorAll("button")) button.disabled = true;
      compose.addEventListener("submit", event => event.preventDefault());
    }
    status.textContent = "Session ended. Sign in again to view the room.";
  }
  async function update() {
    if (stopped || updating) return;
    const panel = document.querySelector("#conversation-panel");
    if (!panel || panel.dataset.live !== "true") return;
    if (document.hidden || !navigator.onLine) {
      schedule(NORMAL,supportsStream(panel));
      return;
    }
    updating=true;
    let delay = NORMAL, deferred = false;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const result = await fetch("/room", {
        credentials: "same-origin", cache: "no-store", redirect: "error",
        signal: controller.signal
      });
      if (result.status === 401 || result.status === 403) {
        deny(panel);
        return;
      }
      if (!result.ok || !result.headers.get("content-type")?.startsWith("text/html"))
        throw new Error("Room update unavailable");
      const html = await result.text();
      const parsed = new DOMParser().parseFromString(html, "text/html");
      const incoming = parsed.querySelector("#conversation-panel");
      if (!incoming || incoming.dataset.live !== "true") throw new Error("Unexpected room page");
      // The server constructs this panel from escaped text only. Preserve the
      // compose form, and don't interrupt someone using its pagination links.
      deferred = incoming.outerHTML !== panel.outerHTML && panel.contains(document.activeElement);
      if (incoming.outerHTML !== panel.outerHTML && !deferred) {
        const before = panel.querySelector(".thread");
        const atBottom = !before || before.scrollHeight-before.scrollTop-before.clientHeight < 48;
        const previousScroll = before?.scrollTop || 0;
        const next = document.importNode(incoming, true);
        panel.replaceWith(next);
        const after = next.querySelector(".thread");
        if (after) after.scrollTop = atBottom ? after.scrollHeight : previousScroll;
      }
      status.textContent = deferred ? "New messages available · move focus out of the conversation to refresh"
        : supportsStream(document.querySelector("#conversation-panel"))
        ? "Live · up to date" : "Up to date · checks every 15 seconds while open";
    } catch {
      delay = BACKOFF;
      status.textContent = "Updates paused temporarily; retrying in one minute.";
    } finally {
      updating=false;
      clearTimeout(timeout);
      const watch=!deferred&&delay===NORMAL&&supportsStream(document.querySelector("#conversation-panel"));
      schedule(watch?1000:delay,watch);
    }
  }
  if(typeof EventSource==="function"&&document.addEventListener){
    document.addEventListener("visibilitychange",()=>{
      if(stopped)return;
      closeWatch();clearTimeout(timer);
      if(!updating){
        const watch=supportsStream(document.querySelector("#conversation-panel"));
        schedule(document.hidden?NORMAL:0,watch);
      }
    });
  }
  const watch=supportsStream(initial);
  schedule(watch?0:NORMAL,watch);
})();
`;
