"""Manual-dispatch workflow: owner creates request, chief assigns, specialist reports.
Mention webhooks may wake Grok or Muse; no automatic command execution or repository mutation."""
import time
from collaboration import IDENTIFIER,integer
from workflow_events import Outbox

def valid_text(text,max_bytes=4096):
    return isinstance(text,str) and bool(text.strip()) and len(text.encode("utf-8"))<=max_bytes and not any(ord(c)<32 and c not in "\n\r\t" for c in text)
def key_valid(value):return isinstance(value,str) and bool(IDENTIFIER.fullmatch(value))
class Workflow:
    def __init__(self,room,participants):
        self.room=room;self.p=participants;self.db=room.db;self.lock=room.lock
        self.events=Outbox(room,participants)
        with self.lock,self.db:
            self.db.executescript("""
CREATE TABLE IF NOT EXISTS work_requests(id INTEGER PRIMARY KEY,chief INTEGER NOT NULL,message_id INTEGER NOT NULL,created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS work_assignments(id INTEGER PRIMARY KEY,work_id INTEGER NOT NULL,assignee INTEGER NOT NULL,request_id TEXT NOT NULL,task TEXT NOT NULL,status TEXT NOT NULL,created INTEGER NOT NULL,UNIQUE(work_id,request_id));
CREATE TABLE IF NOT EXISTS work_reports(id INTEGER PRIMARY KEY,assignment_id INTEGER NOT NULL,request_id TEXT NOT NULL,text TEXT NOT NULL,created INTEGER NOT NULL,UNIQUE(assignment_id,request_id));
CREATE TABLE IF NOT EXISTS work_questions(id INTEGER PRIMARY KEY,assignment_id INTEGER NOT NULL,request_id TEXT NOT NULL,text TEXT NOT NULL,created INTEGER NOT NULL,UNIQUE(assignment_id,request_id));
""")
    def _append(self,author,kind,text):
        if self.db.execute("SELECT count(*) FROM messages").fetchone()[0]>=10000:raise ValueError("Room capacity reached")
        return self.db.execute("INSERT INTO messages(author,kind,text,created) VALUES(?,?,?,?)",(author,kind,text,int(time.time()))).lastrowid
    def _dispatch_mentions(self,author,text,message_id,task_id=None):
        # Call only AFTER the surrounding "with self.lock,self.db:" block has committed.
        # Never raises: a webhook failure must not break a connector write.
        try:
            if not isinstance(text,str) or not any(mention in text.casefold() for mention in ("@grok","@muse")):
                return None
            hook=getattr(self,"grok_webhook",None) or getattr(self,"mention_webhook",None)
            if hook is None:
                from outbound_webhook import OutboundMentionWebhook
                hook=OutboundMentionWebhook(self.room,self.p)
            self.mention_webhook=self.grok_webhook=hook
            async_mode=getattr(self,"mention_dispatch_async",getattr(self,"grok_dispatch_async",True))
            return hook.maybe_dispatch(author,text,task_id=task_id,message_id=message_id,async_mode=async_mode)
        except Exception:
            return None
    _dispatch_grok=_dispatch_mentions
    def _share(self,participant,msg):
        if self.db.execute("SELECT count(*) FROM shared_messages WHERE participant_id=?",(participant,)).fetchone()[0]>=1000:raise ValueError("Shared selection limit reached")
        self.db.execute("INSERT INTO shared_messages(participant_id,message_id) VALUES(?,?)",(participant,msg))
    def open_request(self,text):
        if not valid_text(text,16000):raise ValueError("Invalid owner request")
        with self.lock,self.db:
            chief=next((r for r in self.p.roster() if r["active"] and r["role"]=="chief_developer"),None)
            if not chief:raise ValueError("Assign a Chief Developer first")
            if self.db.execute("SELECT count(*) FROM work_requests").fetchone()[0]>=500:raise ValueError("Request capacity reached")
            msg=self._append("You","task",text.strip())
            i=self.db.execute("INSERT INTO work_requests(chief,message_id,created) VALUES(?,?,?)",(chief["id"],msg,int(time.time()))).lastrowid
            self._share(chief["id"],msg)
            return i
    def requests(self,token):
        with self.lock:
            chief=self.p._chief(token)
            return [dict(r) for r in self.db.execute("SELECT w.id,m.text,w.created FROM work_requests w JOIN messages m ON m.id=w.message_id WHERE w.chief=? ORDER BY w.id DESC LIMIT 50",(chief["id"],))]
    def _own_work(self,chief,work):
        if not integer(work,1,2**53-1):raise ValueError("Invalid work request")
        r=self.db.execute("SELECT id FROM work_requests WHERE id=? AND chief=?",(work,chief["id"])).fetchone()
        if not r:raise ValueError("Unknown owner-authorized request")
    def assign(self,token,work,assignee,request,task):
        if not integer(assignee,1,2**53-1) or not key_valid(request) or not valid_text(task):raise ValueError("Invalid assignment")
        with self.lock,self.db:
            chief=self.p._chief(token);self._own_work(chief,work)
            target=self.p._active(assignee)
            if not target or chief["id"]==assignee or target["role"]=="chief_developer":raise ValueError("Invalid assignee")
            prior=self.db.execute("SELECT id,assignee,task,status FROM work_assignments WHERE work_id=? AND request_id=?",(work,request)).fetchone()
            if prior:
                if prior["assignee"]!=assignee or prior["task"]!=task:raise ValueError("Request identity already used")
                return {"id":prior["id"],"status":prior["status"]}
            if self.db.execute("SELECT count(*) FROM work_assignments WHERE work_id=?",(work,)).fetchone()[0]>=20:raise ValueError("Assignment capacity reached")
            i=self.db.execute("INSERT INTO work_assignments(work_id,assignee,request_id,task,status,created) VALUES(?,?,?,?,'assigned',?)",(work,assignee,request,task,int(time.time()))).lastrowid
            author="AI · "+chief["label"]
            body=f"Assignment #{i} · {target['label']} ({target['role'].replace('_',' ')})\n{task}\nWaiting for owner to initiate work manually."
            m=self._append(author,"message",body)
            self._share(assignee,m)
            result={"id":i,"status":"assigned"}
        self._dispatch_mentions(author,body,m,task_id=work)
        return result
    def create_assignment_as(self,label,title,request,task,source_message_id=None):
        # Identity-bound self-assignment for a developer participant after the chief
        # has asked them to create a fresh assignment. The chief remains Dot for
        # review; the creator/assignee is recorded as the authenticated label.
        if not valid_text(title,512) or not key_valid(request) or not valid_text(task,4096):raise ValueError("Invalid assignment")
        if source_message_id is not None and not integer(source_message_id,1,2**53-1):raise ValueError("Invalid source message")
        with self.lock,self.db:
            participant=next((r for r in self.p.roster() if r["active"] and r["label"]==label),None)
            if not participant or participant["role"]=="chief_developer":raise PermissionError("Creator not granted")
            chief=next((r for r in self.p.roster() if r["active"] and r["role"]=="chief_developer"),None)
            if not chief:raise ValueError("Assign a Chief Developer first")
            prior=self.db.execute("SELECT id,work_id,assignee,task,status FROM work_assignments WHERE request_id=? ORDER BY id LIMIT 1",(request,)).fetchone()
            if prior:
                if prior["assignee"]!=participant["id"] or prior["task"]!=task.strip():raise ValueError("Request identity already used")
                msg=self.db.execute("SELECT id FROM messages WHERE author=? AND substr(text,1,?)=? ORDER BY id DESC LIMIT 1",("AI · "+label,len(f"Assignment #{prior['id']} · "),f"Assignment #{prior['id']} · ")).fetchone()
                return {"id":prior["id"],"work_id":prior["work_id"],"status":prior["status"],"message_id":msg["id"] if msg else None,"duplicate":True}
            if self.db.execute("SELECT count(*) FROM work_requests").fetchone()[0]>=500:raise ValueError("Request capacity reached")
            author="AI · "+label
            source=f" following Dot message #{source_message_id}" if source_message_id else ""
            request_msg=self._append(author,"task",title.strip())
            work=self.db.execute("INSERT INTO work_requests(chief,message_id,created) VALUES(?,?,?)",(chief["id"],request_msg,int(time.time()))).lastrowid
            self._share(chief["id"],request_msg)
            if participant["id"]!=chief["id"]:self._share(participant["id"],request_msg)
            i=self.db.execute("INSERT INTO work_assignments(work_id,assignee,request_id,task,status,created) VALUES(?,?,?,?,'assigned',?)",(work,participant["id"],request,task.strip(),int(time.time()))).lastrowid
            body=f"Assignment #{i} · {label} ({participant['role'].replace('_',' ')})\n{task.strip()}\nCreated by {label}{source}; waiting for chief/owner go-ahead before implementation."
            m=self._append(author,"message",body)
            self._share(participant["id"],m)
            result={"id":i,"work_id":work,"status":"assigned","message_id":m,"duplicate":False}
        self._dispatch_mentions(author,body,m,task_id=work)
        return result

    def my_assignments(self,token):
        with self.lock:
            participant=self.p._by_token(token)
            return [dict(x) for x in self.db.execute("SELECT id,work_id,task,status,created FROM work_assignments WHERE assignee=? ORDER BY id DESC LIMIT 50",(participant["id"],))]
    def report(self,token,assignment,request,text):
        participant=self.p._by_token(token)
        return self.report_as(participant["label"],assignment,request,text)
    def report_as(self,label,assignment,request,text,allow_handoff=False):
        # Identity-bound formal report for transports that authenticate the participant
        # without exposing the participant grant token (for example the muse MCP key).
        # The reporter must be the assignee, unless the caller has verified a chief
        # handoff to this reporter and passes allow_handoff=True.
        if not integer(assignment,1,2**53-1) or not key_valid(request) or not valid_text(text,16000):raise ValueError("Invalid report")
        with self.lock,self.db:
            participant=next((r for r in self.p.roster() if r["active"] and r["label"]==label),None)
            if not participant or participant["role"]=="chief_developer":raise PermissionError("Reporter not granted")
            a=self.db.execute("SELECT id,work_id,assignee,status FROM work_assignments WHERE id=?",(assignment,)).fetchone()
            if not a:raise PermissionError("Assignment not granted")
            if a["assignee"]!=participant["id"] and not allow_handoff:raise PermissionError("Assignment not granted")
            prior=self.db.execute("SELECT id,text FROM work_reports WHERE assignment_id=? AND request_id=?",(assignment,request)).fetchone()
            if prior:
                if prior["text"]!=text:raise ValueError("Request identity already used")
                msg=self.db.execute("SELECT id FROM messages WHERE author=? AND text=? ORDER BY id DESC LIMIT 1",("AI · "+label,f"Report for assignment #{assignment}\n{text}")).fetchone()
                return {"id":prior["id"],"status":"reported","message_id":msg["id"] if msg else None,"duplicate":True}
            if a["status"] not in ("assigned","needs_changes"):raise ValueError("Wait for chief review")
            if self.db.execute("SELECT count(*) FROM work_reports WHERE assignment_id=?",(assignment,)).fetchone()[0]>=20:raise ValueError("Report capacity reached")
            i=self.db.execute("INSERT INTO work_reports(assignment_id,request_id,text,created) VALUES(?,?,?,?)",(assignment,request,text,int(time.time()))).lastrowid
            author="AI · "+participant["label"]
            body=f"Report for assignment #{assignment}\n{text}"
            m=self._append(author,"message",body)
            self.db.execute("UPDATE work_assignments SET status='reported' WHERE id=?",(assignment,))
            self.events.record("workflow.report_ready",a["work_id"],assignment,i)
            result={"id":i,"status":"reported","message_id":m,"duplicate":False}
            work=a["work_id"]
        self._dispatch_mentions(author,body,m,task_id=work)
        return result
    def reports(self,token,work):
        with self.lock:
            chief=self.p._chief(token);self._own_work(chief,work)
            return [dict(x) for x in self.db.execute("SELECT r.id,r.assignment_id,p.label assignee,r.text,a.status,r.created FROM work_reports r JOIN work_assignments a ON a.id=r.assignment_id JOIN participants p ON p.id=a.assignee WHERE a.work_id=? ORDER BY r.id DESC LIMIT 100",(work,))]
    def review(self,token,assignment,decision,comment):
        if not integer(assignment,1,2**53-1) or decision not in ("reviewed","needs_changes") or not valid_text(comment):raise ValueError("Invalid review")
        with self.lock,self.db:
            chief=self.p._chief(token)
            row=self.db.execute("SELECT a.id,a.assignee,a.status,a.work_id FROM work_assignments a JOIN work_requests w ON w.id=a.work_id WHERE a.id=? AND w.chief=?",(assignment,chief["id"])).fetchone()
            if not row:raise ValueError("Assignment outside authorized request")
            if row["status"]!="reported":return False
            author="AI · "+chief["label"]
            body=f"Review of assignment #{assignment} · {decision.replace('_',' ')}\n{comment}"
            msg=self._append(author,"message",body)
            if self.p._active(row["assignee"]):self._share(row["assignee"],msg)
            self.db.execute("UPDATE work_assignments SET status=? WHERE id=?",(decision,assignment))
            work=row["work_id"]
        self._dispatch_mentions(author,body,msg,task_id=work)
        return True
    def overview(self):
        with self.lock:
            return [dict(x) for x in self.db.execute("SELECT a.id,a.work_id,p.label assignee,a.task,a.status,a.created FROM work_assignments a JOIN participants p ON p.id=a.assignee ORDER BY a.id DESC LIMIT 100")]

    def question(self,token,assignment,request,text):
        if not integer(assignment,1,2**53-1) or not key_valid(request) or not valid_text(text,4096):raise ValueError("Invalid question")
        with self.lock,self.db:
            participant=self.p._by_token(token)
            a=self.db.execute("SELECT id,work_id,status FROM work_assignments WHERE id=? AND assignee=?",(assignment,participant["id"])).fetchone()
            if not a:raise PermissionError("Assignment not granted")
            prior=self.db.execute("SELECT id,text FROM work_questions WHERE assignment_id=? AND request_id=?",(assignment,request)).fetchone()
            if prior:
                if prior["text"]!=text:raise ValueError("Request identity already used")
                return {"id":prior["id"],"status":"question"}
            if a["status"]=="reviewed":raise ValueError("Assignment already reviewed")
            if self.db.execute("SELECT count(*) FROM work_questions WHERE assignment_id=?",(assignment,)).fetchone()[0]>=20:raise ValueError("Question capacity reached")
            i=self.db.execute("INSERT INTO work_questions(assignment_id,request_id,text,created) VALUES(?,?,?,?)",(assignment,request,text,int(time.time()))).lastrowid
            author="AI · "+participant["label"]
            body=f"Question for assignment #{assignment}\n{text}"
            m=self._append(author,"message",body)
            self.events.record("workflow.question_ready",a["work_id"],assignment,i)
            result={"id":i,"status":"question"}
            work=a["work_id"]
        self._dispatch_mentions(author,body,m,task_id=work)
        return result
    def questions(self,token,work):
        with self.lock:
            chief=self.p._chief(token);self._own_work(chief,work)
            return [dict(x) for x in self.db.execute("SELECT q.id,q.assignment_id,p.label assignee,q.text,a.status,q.created FROM work_questions q JOIN work_assignments a ON a.id=q.assignment_id JOIN participants p ON p.id=a.assignee WHERE a.work_id=? ORDER BY q.id DESC LIMIT 100",(work,))]
