"""Durable, metadata-only report and question notifications.
No assignment activation event or external action dispatch."""
from datetime import datetime,timezone
import time
from collaboration import integer

EVENT_NAMES={"workflow.report_ready","workflow.question_ready"}
PAYLOAD_SCHEMA={"type":"object","properties":{"work_id":{"type":"integer"},"assignment_id":{"type":"integer"},"record_id":{"type":"integer"}},"required":["work_id","assignment_id","record_id"],"additionalProperties":False}
def catalog():
    return [{"name":name,"description":desc,"delivery":["webhook"],"inputSchema":{"type":"object","properties":{"work_id":{"type":"integer","minimum":1}},"required":["work_id"],"additionalProperties":False},"payloadSchema":PAYLOAD_SCHEMA} for name,desc in (("workflow.report_ready","A report for the selected owner-authorized work request is available for review."),("workflow.question_ready","A question for the selected owner-authorized work request is available for review."))]

class Outbox:
    def __init__(self,room,participants):
        self.room=room;self.p=participants;self.db=room.db;self.lock=room.lock
        with self.lock,self.db:
            self.db.executescript("""
CREATE TABLE IF NOT EXISTS workflow_notifications(id INTEGER PRIMARY KEY,event_name TEXT NOT NULL,work_id INTEGER NOT NULL,assignment_id INTEGER NOT NULL,record_id INTEGER NOT NULL,created INTEGER NOT NULL,UNIQUE(event_name,record_id));
""")
    def record(self,name,work,assignment,record):
        # Caller holds the room lock and encloses this in the same transaction
        # as the authorized report/question. No network, no wake, no execution.
        if name not in EVENT_NAMES or any(not integer(x,1,2**53-1) for x in (work,assignment,record)):raise ValueError("Invalid notification metadata")
        self.db.execute("INSERT OR IGNORE INTO workflow_notifications(event_name,work_id,assignment_id,record_id,created) VALUES(?,?,?,?,?)",(name,work,assignment,record,int(time.time())))
    def _authorized_work(self,grant,work):
        if not integer(work,1,2**53-1):raise ValueError("Invalid work request")
        chief=self.p._chief(grant)
        if not self.db.execute("SELECT id FROM work_requests WHERE id=? AND chief=?",(work,chief["id"])).fetchone():raise ValueError("Unknown authorized work request")
        return chief["id"]
    def owner_summary(self):
        with self.lock:
            values={r["event_name"]:r["n"] for r in self.db.execute("SELECT event_name,count(*) n FROM workflow_notifications GROUP BY event_name")}
            return {"report_events":values.get("workflow.report_ready",0),"question_events":values.get("workflow.question_ready",0),"provider_delivery":"not_connected"}
    def list_for_chief(self,grant,work,after=0):
        if not integer(after,0,2**53-1):raise ValueError("Invalid cursor")
        with self.lock:
            self._authorized_work(grant,work)
            rows=self.db.execute("SELECT * FROM workflow_notifications WHERE work_id=? AND id>? ORDER BY id LIMIT 50",(work,after)).fetchall()
            return [{"eventId":f"workflow-{r['id']}", "name":r["event_name"],"timestamp":datetime.fromtimestamp(r["created"],timezone.utc).isoformat(),"data":{"work_id":r["work_id"],"assignment_id":r["assignment_id"],"record_id":r["record_id"]},"cursor":str(r["id"])} for r in rows]

# Fixture-only subscription and signing model. Production network delivery
# intentionally requires a separately qualified authenticated transport.
import base64,binascii,hashlib,hmac,json,secrets
from urllib.parse import urlsplit

def _secret(raw):
    if not isinstance(raw,str) or not raw.startswith("whsec_"):raise ValueError("Invalid signing secret")
    try:key=base64.b64decode(raw[6:],validate=True)
    except (ValueError,binascii.Error):raise ValueError("Invalid signing secret") from None
    if not 24<=len(key)<=64:raise ValueError("Invalid signing secret length")
    return key
def _signed(subscription,event_id,payload,secret):
    body=json.dumps(payload,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()
    if len(body)>262144:raise ValueError("Oversized event")
    ts=str(int(time.time()))
    digest=hmac.new(_secret(secret),(event_id+"."+ts+".").encode()+body,hashlib.sha256).digest()
    headers={"Content-Type":"application/json","webhook-id":event_id,"webhook-timestamp":ts,"webhook-signature":"v1,"+base64.b64encode(digest).decode(),"X-MCP-Subscription-Id":subscription}
    return headers,body

class NotificationSubscriptions:
    """Local qualification model. Caller injects a trusted fixture transport;
    this class never resolves or makes outbound network requests itself."""
    def __init__(self,outbox,approved_fixture_urls,fixture_transport):
        self.outbox=outbox;self.db=outbox.db;self.lock=outbox.lock;self.p=outbox.p
        self.approved=frozenset(approved_fixture_urls);self.transport=fixture_transport
        if not callable(fixture_transport):raise ValueError("Explicit fixture transport required")
        with self.lock,self.db:
            self.db.executescript("""
CREATE TABLE IF NOT EXISTS notification_subscriptions(id TEXT PRIMARY KEY,chief INTEGER NOT NULL,work_id INTEGER NOT NULL,event_name TEXT NOT NULL,url TEXT NOT NULL,secret TEXT NOT NULL,expires INTEGER NOT NULL,cursor INTEGER NOT NULL,enabled INTEGER NOT NULL);
""")
    def _url(self,url):
        if not isinstance(url,str) or url not in self.approved:raise ValueError("Destination not explicitly approved")
        p=urlsplit(url)
        if p.scheme!="https" or not p.hostname or p.username or p.password or p.fragment or p.port not in (None,443):raise ValueError("Invalid destination")
        return url
    def subscribe(self,grant,work,name,url,secret):
        if name not in EVENT_NAMES:raise ValueError("Unknown event")
        self._url(url);_secret(secret)
        with self.lock:
            chief=self.outbox._authorized_work(grant,work)
            sid=hashlib.sha256(json.dumps([chief,work,name,url],separators=(",",":")).encode()).hexdigest()
            if self.db.execute("SELECT count(*) FROM notification_subscriptions").fetchone()[0]>=100 and not self.db.execute("SELECT 1 FROM notification_subscriptions WHERE id=?",(sid,)).fetchone():raise ValueError("Subscription capacity reached")
        challenge=secrets.token_urlsafe(32);event_id="verification-"+secrets.token_urlsafe(16)
        h,b=_signed(sid,event_id,{"type":"verification","challenge":challenge},secret)
        status,body=self.transport(url,h,b)
        echo=body.get("challenge") if isinstance(body,dict) else None
        if not 200<=status<300 or not isinstance(echo,str) or not hmac.compare_digest(echo,challenge):raise ValueError("Callback verification failed")
        with self.lock,self.db:
            if self.outbox._authorized_work(grant,work)!=chief:raise PermissionError("Subscription denied")
            now=int(time.time())
            cursor=self.db.execute("SELECT COALESCE(MAX(id),0) FROM workflow_notifications WHERE work_id=?",(work,)).fetchone()[0]
            prior=self.db.execute("SELECT cursor,enabled FROM notification_subscriptions WHERE id=?",(sid,)).fetchone()
            if prior and prior["enabled"]:cursor=prior["cursor"]
            self.db.execute("INSERT INTO notification_subscriptions VALUES(?,?,?,?,?,?,?,?,1) ON CONFLICT(id) DO UPDATE SET secret=excluded.secret,expires=excluded.expires,cursor=excluded.cursor,enabled=1",(sid,chief,work,name,url,secret,now+3600,cursor))
            return {"id":sid,"refreshBefore":datetime.fromtimestamp(now+3600,timezone.utc).isoformat(),"cursor":str(cursor),"truncated":False}
    def _owned(self,grant,sid):
        chief=self.p._chief(grant)
        r=self.db.execute("SELECT * FROM notification_subscriptions WHERE id=? AND chief=?",(sid,chief["id"])).fetchone()
        if not r:raise PermissionError("Subscription denied")
        self.outbox._authorized_work(grant,r["work_id"])
        return r
    def unsubscribe(self,grant,sid):
        with self.lock,self.db:
            self._owned(grant,sid)
            self.db.execute("UPDATE notification_subscriptions SET enabled=0,secret='' WHERE id=?",(sid,))
    def deliver_pending(self,grant,sid):
        # Bounded fixture delivery; no background scheduler, callback ingest,
        # automatic model invocation or implicit task execution.
        with self.lock:
            r=self._owned(grant,sid)
            if not r["enabled"] or r["expires"]<=time.time():return 0
            records=self.outbox.list_for_chief(grant,r["work_id"],r["cursor"])
        count=0
        for event in records:
            with self.lock:
                current=self._owned(grant,sid)
                if not current["enabled"] or current["expires"]<=time.time():break
                marker=int(event["cursor"])
                if marker<=current["cursor"]:continue
                if event["name"]==current["event_name"]:
                    self._url(current["url"])
                    h,b=_signed(sid,event["eventId"],event,current["secret"])
                    status,_=self.transport(current["url"],h,b)
                    if not 200<=status<300:break
                    count+=1
                with self.db:self.db.execute("UPDATE notification_subscriptions SET cursor=? WHERE id=? AND cursor<?",(marker,sid,marker))
        return count

class EventRPC:
    """Qualification-only MCP Events method adapter; not mounted in HTTP or
    the existing stdio connector. Authentication is provided explicitly by
    the fixture, never by request fields. No agent tools or wake endpoint."""
    def __init__(self,outbox,subscriptions):
        self.outbox=outbox;self.subs=subscriptions
    def call(self,grant,method,params):
        with self.outbox.lock:chief=self.outbox.p._chief(grant)["id"]
        if not isinstance(params,dict):raise ValueError("Invalid parameters")
        if method=="events/list":
            if params:raise ValueError("Invalid catalog request")
            return {"events":catalog()}
        if method not in ("events/subscribe","events/unsubscribe"):raise ValueError("Unsupported method")
        allowed={"name","arguments","delivery","cursor"} if method=="events/subscribe" else {"name","arguments","delivery"}
        if set(params)-allowed or not {"name","arguments","delivery"}.issubset(params):raise ValueError("Invalid subscription")
        name=params["name"];args=params["arguments"];delivery=params["delivery"]
        if not isinstance(name,str) or name not in EVENT_NAMES or not isinstance(args,dict) or set(args)!={"work_id"} or not isinstance(delivery,dict) or delivery.get("mode")!="webhook":raise ValueError("Invalid subscription")
        work=args["work_id"]
        with self.outbox.lock:self.outbox._authorized_work(grant,work)
        if method=="events/subscribe":
            if set(delivery)!={"mode","url","secret"} or params.get("cursor") is not None:raise ValueError("Unsupported fixture subscription options")
            return self.subs.subscribe(grant,work,name,delivery["url"],delivery["secret"])
        if set(delivery)!={"mode","url"}:raise ValueError("Invalid unsubscribe")
        url=self.subs._url(delivery["url"])
        sid=hashlib.sha256(json.dumps([chief,work,name,url],separators=(",",":")).encode()).hexdigest()
        self.subs.unsubscribe(grant,sid)
        return {}
