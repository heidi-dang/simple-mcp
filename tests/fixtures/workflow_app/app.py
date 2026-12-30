"""Owner-only local chat. Mention webhooks may wake Grok or Muse; no command execution."""
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, urlencode, parse_qs
from urllib.request import Request, urlopen
from http.cookies import SimpleCookie
from pathlib import Path
import hashlib, json, os, secrets, sqlite3, threading, time

ROOT = Path(__file__).resolve().parent
OWNER_ID = 35790
OWNER_LOGIN = "heidi-dang"
def owner_allowed(profile):
    return type(profile.get("id")) is int and profile["id"] == OWNER_ID and profile.get("login") == OWNER_LOGIN

@dataclass(frozen=True)
class Config:
    origin: str
    client_id: str
    secret: str
    @property
    def ready(self):
        u=urlsplit(self.origin)
        return bool(self.client_id and self.secret and u.scheme=="https" and u.hostname and not u.username and not u.password and not u.path and not u.query and not u.fragment)
    @property
    def callback(self): return self.origin+"/auth/callback"

def digest(s): return hashlib.sha256(s.encode()).hexdigest()

class Room:
    def __init__(self,path):
        self.db=sqlite3.connect(path,check_same_thread=False)
        self.db.row_factory=sqlite3.Row
        self.lock=threading.RLock()
        with self.lock,self.db:
            self.db.executescript("""
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, author TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS states(key TEXT PRIMARY KEY, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(key TEXT PRIMARY KEY, expires INTEGER NOT NULL);
""")
    def close(self): self.db.close()
    def _token(self,table,ttl):
        token=secrets.token_urlsafe(32)
        now=int(time.time())
        with self.lock,self.db:
            self.db.execute(f"DELETE FROM {table} WHERE expires<=?",(now,))
            n=self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            if n>=100: raise ValueError("Too many active requests")
            self.db.execute(f"INSERT INTO {table} VALUES(?,?)",(digest(token),now+ttl))
        return token
    def new_state(self): return self._token("states",300)
    def consume_state(self,state):
        if not state or len(state)>128: return False
        with self.lock,self.db:
            key=digest(state)
            row=self.db.execute("SELECT expires FROM states WHERE key=?",(key,)).fetchone()
            self.db.execute("DELETE FROM states WHERE key=?",(key,))
            return bool(row and row[0]>time.time())
    def new_session(self): return self._token("sessions",3600)
    def valid_session(self,token):
        if not token or len(token)>128: return False
        with self.lock:
            row=self.db.execute("SELECT expires FROM sessions WHERE key=?",(digest(token),)).fetchone()
            return bool(row and row[0]>time.time())
    def logout(self,token):
        with self.lock,self.db: self.db.execute("DELETE FROM sessions WHERE key=?",(digest(token),))
    def add(self,author,kind,text):
        if not isinstance(text,str) or not text.strip() or len(text.encode("utf-8"))>16000: raise ValueError("Enter 1–16000 bytes")
        if not isinstance(author,str) or not author or len(author)>80 or kind not in ("task","message","pending"): raise ValueError("Invalid message")
        with self.lock,self.db:
            if self.db.execute("SELECT count(*) FROM messages").fetchone()[0]>=10000: raise ValueError("Room capacity reached")
            return self.db.execute("INSERT INTO messages(author,kind,text,created) VALUES(?,?,?,?)",(author,kind,text.strip(),int(time.time()))).lastrowid
    def review(self,i,decision):
        if decision not in ("approved","rejected"): return False
        with self.lock,self.db:
            return self.db.execute("UPDATE messages SET kind=? WHERE id=? AND kind='pending'",(decision,i)).rowcount==1
    def messages(self,after=0):
        with self.lock:
            if after:
                rows=self.db.execute("SELECT * FROM messages WHERE id>? ORDER BY id LIMIT 100",(after,)).fetchall()
            else:
                rows=self.db.execute("SELECT * FROM (SELECT * FROM messages ORDER BY id DESC LIMIT 100) ORDER BY id").fetchall()
            return [dict(x) for x in rows]

def github_profile(config,code):
    headers={"Accept":"application/json","User-Agent":"LocalWorkflowChat"}
    data=urlencode({"client_id":config.client_id,"client_secret":config.secret,"code":code,"redirect_uri":config.callback}).encode()
    with urlopen(Request("https://github.com/login/oauth/access_token",data=data,headers=headers),timeout=10) as r:
        token=json.loads(r.read(65536)).get("access_token")
    if not token: return {}
    with urlopen(Request("https://api.github.com/user",headers={**headers,"Authorization":"Bearer "+token}),timeout=10) as r:
        return json.loads(r.read(65536))

def create_server(room,config,port=8766,profile_lookup=github_profile,start_worker=True,mcp_transport=None,outbound_webhook=None):
    from collaboration import Participants
    participants=Participants(room)
    from manual_workflow import Workflow
    workflow=Workflow(room,participants)
    from mcp_events import MCP_PROTOCOL_VERSION, MCPEventsService, PARSE_ERROR_CODE
    mcp_events=MCPEventsService(room,participants,workflow.events,transport=mcp_transport)
    from outbound_webhook import OutboundMentionWebhook
    mention_webhook=outbound_webhook if outbound_webhook is not None else OutboundMentionWebhook(room,participants)
    grok_webhook=mention_webhook
    sse_slots=threading.BoundedSemaphore(8)
    class Handler(BaseHTTPRequestHandler):
        protocol_version="HTTP/1.1"
        def log_message(self,*args): pass  # Callback query parameters must not be logged.
        def cookie(self,name):
            c=SimpleCookie()
            try: c.load(self.headers.get("Cookie",""))
            except Exception: return ""
            return c[name].value if name in c else ""
        def auth(self): return config.ready and room.valid_session(self.cookie("workflow_session"))
        def respond(self,status,data=b"",content_type="text/plain; charset=utf-8",extra=()):
            if isinstance(data,str): data=data.encode()
            self.send_response(status)
            self.send_header("Content-Type",content_type)
            self.send_header("Content-Length",str(len(data)))
            self.send_header("Cache-Control","no-store")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Referrer-Policy","no-referrer")
            self.send_header("Content-Security-Policy","default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            for k,v in extra: self.send_header(k,v)
            self.end_headers()
            self.wfile.write(data)
        def json(self,status,data): self.respond(status,json.dumps(data),"application/json; charset=utf-8")
        def redirect(self,location,cookies=()):
            self.respond(303,b"",extra=[("Location",location)]+[("Set-Cookie",c) for c in cookies])
        def do_GET(self):
            u=urlsplit(self.path)
            path=u.path
            if path in ("/healthz","/api/muse-webhook/health"):
                self.json(200,{"ok":True});return
            if path=="/":
                self.respond(200,(ROOT/("chat.html" if self.auth() else "login.html")).read_bytes(),"text/html; charset=utf-8")
                return
            if path in ("/style.css","/chat.js"):
                self.respond(200,(ROOT/path[1:]).read_bytes(), "text/css" if path.endswith(".css") else "text/javascript")
                return
            if path=="/auth/start":
                if not config.ready: self.respond(503,"GitHub OAuth is not configured.");return
                try: state=room.new_state()
                except ValueError: self.respond(429,"Try again later.");return
                q=urlencode({"client_id":config.client_id,"redirect_uri":config.callback,"state":state})
                self.redirect("https://github.com/login/oauth/authorize?"+q,[f"workflow_state={state}; Path=/auth; Max-Age=300; HttpOnly; Secure; SameSite=Lax"])
                return
            if path=="/auth/callback":
                args=parse_qs(u.query)
                state=args.get("state",[""])[0]; code=args.get("code",[""])[0]
                if not config.ready or not state or not secrets.compare_digest(state,self.cookie("workflow_state")) or not room.consume_state(state) or not code or len(code)>512:
                    self.respond(403,"Invalid login.");return
                try:
                    if not owner_allowed(profile_lookup(config,code)):
                        self.respond(403,"This room is restricted to its owner.");return
                    token=room.new_session()
                except Exception:
                    self.respond(503,"Login unavailable.");return
                self.redirect("/",[f"workflow_session={token}; Path=/; Max-Age=3600; HttpOnly; Secure; SameSite=Lax","workflow_state=; Path=/auth; Max-Age=0; HttpOnly; Secure; SameSite=Lax"])
                return
            if path not in ("/api/messages","/api/events","/api/participants","/api/delegations","/api/workflow","/api/notifications"):
                self.respond(404,"Not found");return
            if not self.auth(): self.respond(401,"Sign in first");return
            if path=="/api/messages": self.json(200,room.messages());return
            if path=="/api/participants": self.json(200,participants.roster());return
            if path=="/api/delegations": self.json(200,participants.delegations());return
            if path=="/api/workflow": self.json(200,workflow.overview());return
            if path=="/api/notifications":
                summary=workflow.events.owner_summary()
                summary["provider_delivery"]="mcp_events_enabled"
                summary["mcp_events_subscriptions"]=mcp_events.active_count()
                summary["grok_webhook"]=mention_webhook.status_summary()
                summary["mention_webhooks"]=mention_webhook.status_summary()["targets"]
                self.json(200,summary);return
            if not sse_slots.acquire(blocking=False): self.respond(429,"Too many connections");return
            try:
                self.send_response(200)
                self.send_header("Content-Type","text/event-stream")
                self.send_header("Cache-Control","no-store")
                self.send_header("X-Accel-Buffering","no")
                self.send_header("Connection","close");self.end_headers()
                self.close_connection=True
                self.connection.settimeout(5)
                previous=None
                end=time.monotonic()+30
                while time.monotonic()<end and self.auth():
                    snapshot=json.dumps(room.messages(),ensure_ascii=False)
                    if snapshot!=previous:
                        self.wfile.write(("event: snapshot\ndata: "+snapshot+"\n\n").encode());self.wfile.flush();previous=snapshot
                    time.sleep(0.5)
            except (BrokenPipeError,ConnectionResetError,TimeoutError): pass
            finally: sse_slots.release()
        def _bearer_token(self):
            auth_header=self.headers.get("Authorization","")
            if not auth_header.startswith("Bearer "): return ""
            return auth_header[7:].strip()
        def _handle_mcp(self):
            token=self._bearer_token()
            if not token:
                self.respond(401,"Unauthorized",extra=[("WWW-Authenticate","Bearer"),("MCP-Protocol-Version",MCP_PROTOCOL_VERSION)])
                return
            if self.headers.get("Content-Type","").split(";")[0].strip().lower()!="application/json":
                self.respond(400,"Content-Type must be application/json",extra=[("MCP-Protocol-Version",MCP_PROTOCOL_VERSION)])
                return
            try:
                n=int(self.headers.get("Content-Length","0"))
                if not 0<n<=65536: raise ValueError()
                payload=json.loads(self.rfile.read(n))
            except Exception:
                self.respond(200,json.dumps({"jsonrpc":"2.0","id":None,"error":{"code":PARSE_ERROR_CODE,"message":"Parse error"}}),"application/json; charset=utf-8",extra=[("MCP-Protocol-Version",MCP_PROTOCOL_VERSION)])
                return
            try:
                resp=mcp_events.handle_jsonrpc(token,payload)
            except PermissionError:
                self.respond(401,"Unauthorized",extra=[("WWW-Authenticate","Bearer"),("MCP-Protocol-Version",MCP_PROTOCOL_VERSION)])
                return
            self.respond(200,json.dumps(resp),"application/json; charset=utf-8",extra=[("MCP-Protocol-Version",MCP_PROTOCOL_VERSION)])
        def do_POST(self):
            if urlsplit(self.path).path=="/api/muse-webhook":
                try:
                    n=int(self.headers.get("Content-Length","0"))
                    if not 0<n<=65536: raise ValueError()
                    raw=self.rfile.read(n)
                    if not mention_webhook.verify_muse_webhook(self.headers,raw):
                        self.respond(401,"Invalid webhook signature");return
                    payload=json.loads(raw)
                    if not isinstance(payload,dict) or payload.get("name")!="workflow.muse_mention":
                        self.respond(400,"Invalid muse webhook payload");return
                    mention_webhook.record_muse_receipt(payload)
                    self.json(200,{"ok":True,"target":"@muse"});return
                except (ValueError,UnicodeError):
                    self.respond(400,"Invalid muse webhook payload");return
            if urlsplit(self.path).path=="/mcp":
                self._handle_mcp();return
            if not self.auth(): self.respond(401,"Sign in first");return
            if self.headers.get("Origin")!=config.origin: self.respond(403,"Origin rejected");return
            if self.path=="/auth/logout":
                room.logout(self.cookie("workflow_session"))
                self.respond(200,"Signed out",extra=[("Set-Cookie","workflow_session=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax")]);return
            if self.path in ("/api/review","/api/delegation-review"): self.respond(410,"Draft approval retired");return
            if self.path not in ("/api/messages","/api/participants","/api/share","/api/revoke","/api/role"): self.respond(404,"Not found");return
            try:
                if self.headers.get("Content-Type","").split(";")[0]!="application/json": raise ValueError()
                n=int(self.headers.get("Content-Length","0"))
                if not 0<n<=20000: raise ValueError()
                body=json.loads(self.rfile.read(n))
                if not isinstance(body,dict): raise ValueError()
                if self.path=="/api/participants":
                    if set(body)!={"label"}:raise ValueError()
                    i,grant=participants.create(body["label"])
                    self.json(201,{"id":i,"grant":grant});return
                if self.path=="/api/share":
                    if set(body)!={"participant","message"}:raise ValueError()
                    participants.share(body["participant"],body["message"]);self.json(200,{"ok":True});return
                if self.path=="/api/revoke":
                    if set(body)!={"participant"}:raise ValueError()
                    if not participants.revoke(body["participant"]):self.respond(409,"Invalid or revoked participant");return
                    self.json(200,{"ok":True});return
                if self.path=="/api/role":
                    if set(body)!={"participant","role"}:raise ValueError()
                    participants.set_role(body["participant"],body["role"]);self.json(200,{"ok":True});return
                kind=body.get("kind")
                if kind=="work":
                    text=body.get("text")
                    i=workflow.open_request(text)
                    mention_webhook.maybe_dispatch("You",text,task_id=i,async_mode=True)
                    self.json(201,{"id":i,"workRequest":True});return
                if kind not in ("task","message"): raise ValueError()
                text=body.get("text")
                i=room.add("You",kind,text)
                mention_webhook.maybe_dispatch("You",text,message_id=i,async_mode=True)
                self.json(201,{"id":i})
            except (ValueError,UnicodeError): self.respond(400,"Invalid message")
    server=ThreadingHTTPServer(("127.0.0.1",port),Handler)
    server.daemon_threads=True
    server.mcp_events=mcp_events
    server.mention_webhook=mention_webhook
    server.grok_webhook=mention_webhook
    _orig_close=server.server_close
    def _close_with_worker():
        mcp_events.stop_worker()
        _orig_close()
    server.server_close=_close_with_worker
    if start_worker:
        mcp_events.start_worker()
    return server

if __name__=="__main__":
    os.umask(0o077)
    cfg=Config(os.getenv("WORKFLOW_ORIGIN",""),os.getenv("GITHUB_CLIENT_ID",""),os.getenv("GITHUB_CLIENT_SECRET",""))
    room=Room(ROOT/"workflow.sqlite")
    server=create_server(room,cfg,int(os.getenv("WORKFLOW_PORT","8766")))
    server.mention_webhook.log_startup_status()
    print("Local workflow chat listening on loopback. OAuth configured:",cfg.ready,flush=True)
    server.serve_forever()
