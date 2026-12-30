"""Owner-curated text collaboration; grants authorize no external execution."""
import hashlib, re, secrets, time
from app import OWNER_ID

ROOM_ID="workflow"
IDENTIFIER=re.compile(r"[A-Za-z0-9._-]{1,128}")
ROLES={"chief_developer","developer","reviewer","tester","designer","researcher"}
LABEL=re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")
def digest(token):return hashlib.sha256(token.encode()).hexdigest()
def integer(v,minimum,maximum):return type(v) is int and minimum<=v<=maximum

class Participants:
    def __init__(self,room):
        self.room=room;self.db=room.db;self.lock=room.lock
        with self.lock,self.db:
            self.db.executescript("""
CREATE TABLE IF NOT EXISTS participants(id INTEGER PRIMARY KEY,label TEXT UNIQUE NOT NULL,token_hash TEXT UNIQUE NOT NULL,expires INTEGER NOT NULL,revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS shared_messages(id INTEGER PRIMARY KEY,participant_id INTEGER NOT NULL,message_id INTEGER NOT NULL,UNIQUE(participant_id,message_id));
CREATE TABLE IF NOT EXISTS participant_drafts(participant_id INTEGER NOT NULL,request_id TEXT NOT NULL,message_id INTEGER NOT NULL,PRIMARY KEY(participant_id,request_id));
CREATE TABLE IF NOT EXISTS participant_roles(participant_id INTEGER PRIMARY KEY,role TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_chief_role ON participant_roles(role) WHERE role='chief_developer';
CREATE TABLE IF NOT EXISTS delegations(id INTEGER PRIMARY KEY,chief INTEGER NOT NULL,assignee INTEGER NOT NULL,role TEXT NOT NULL,task TEXT NOT NULL,request_id TEXT NOT NULL,status TEXT NOT NULL,created INTEGER NOT NULL,UNIQUE(chief,request_id));
""")
    def create(self,label):
        if not isinstance(label,str) or not LABEL.fullmatch(label) or label.casefold() in ("you","owner","system","imported model draft"):raise ValueError("Invalid participant label")
        token=secrets.token_urlsafe(32)
        now=int(time.time())
        with self.lock,self.db:
            if self.db.execute("SELECT count(*) FROM participants").fetchone()[0]>=8:raise ValueError("Participant capacity reached")
            if self.db.execute("SELECT id FROM participants WHERE lower(label)=lower(?)",(label,)).fetchone():raise ValueError("Label already used")
            row=self.db.execute("INSERT INTO participants(label,token_hash,expires) VALUES(?,?,?)",(label,digest(token),now+86400))
            return row.lastrowid,token
    def roster(self):
        with self.lock:
            return [{"id":r["id"],"label":r["label"],"active":not r["revoked"] and r["expires"]>time.time(),"expires":r["expires"],"role":r["role"]} for r in self.db.execute("SELECT p.id,p.label,p.expires,p.revoked,COALESCE(r.role,'developer') role FROM participants p LEFT JOIN participant_roles r ON r.participant_id=p.id ORDER BY p.id")]
    def revoke(self,participant):
        if not integer(participant,1,2**53-1):raise ValueError("Invalid participant")
        with self.lock,self.db:
            return self.db.execute("UPDATE participants SET revoked=1 WHERE id=? AND revoked=0",(participant,)).rowcount==1
    def _by_token(self,token):
        if not isinstance(token,str) or not 20<=len(token)<=128:raise PermissionError("Grant denied")
        row=self.db.execute("SELECT id,label,expires,revoked FROM participants WHERE token_hash=?",(digest(token),)).fetchone()
        if not row or row["revoked"] or row["expires"]<=time.time():raise PermissionError("Grant denied")
        return row
    def share(self,participant,message_id):
        if not integer(participant,1,2**53-1) or not integer(message_id,1,2**53-1):raise ValueError("Invalid selection")
        with self.lock,self.db:
            row=self.db.execute("SELECT expires,revoked FROM participants WHERE id=?",(participant,)).fetchone()
            if not row or row["revoked"] or row["expires"]<=time.time():raise ValueError("Participant is inactive")
            msg=self.db.execute("SELECT kind FROM messages WHERE id=?",(message_id,)).fetchone()
            if not msg or msg["kind"] not in ("task","message","approved"):raise ValueError("Only owner messages or approved drafts can be shared")
            if self.db.execute("SELECT count(*) FROM shared_messages WHERE participant_id=?",(participant,)).fetchone()[0]>=1000:raise ValueError("Shared selection limit reached")
            self.db.execute("INSERT OR IGNORE INTO shared_messages(participant_id,message_id) VALUES(?,?)",(participant,message_id))
    def read(self,token,after=0,limit=20):
        if not integer(after,0,2**53-1) or not integer(limit,1,50):raise ValueError("Invalid page")
        with self.lock:
            grant=self._by_token(token)
            rows=self.db.execute("SELECT s.id,m.author,m.kind,m.text FROM shared_messages s JOIN messages m ON m.id=s.message_id WHERE s.participant_id=? AND s.id>? AND m.kind IN ('message','task','approved') ORDER BY s.id LIMIT ?",(grant["id"],after,limit+1)).fetchall()
            page=[{"id":r["id"],"roomId":ROOM_ID,"humanId":OWNER_ID,"kind":"human","sourceAuthor":r["author"],"text":r["text"]} for r in rows[:limit]]
            return {"messages":page,"nextCursor":page[-1]["id"] if page else after,"hasMore":len(rows)>limit}
    def submit(self,token,request_id,text):
        if not isinstance(request_id,str) or not IDENTIFIER.fullmatch(request_id) or not isinstance(text,str) or not text.strip() or len(text.encode())>4096 or any(ord(c)<32 and c not in "\n\r\t" for c in text):raise ValueError("Invalid draft")
        with self.lock,self.db:
            grant=self._by_token(token)
            prior=self.db.execute("SELECT m.id,m.text,m.kind FROM participant_drafts d JOIN messages m ON m.id=d.message_id WHERE d.participant_id=? AND d.request_id=?",(grant["id"],request_id)).fetchone()
            if prior:
                if prior["text"]!=text:raise ValueError("Request identity already used")
                return self._receipt(grant,prior["id"],request_id,text,prior["kind"])
            if self.db.execute("SELECT count(*) FROM messages").fetchone()[0]>=10000 or self.db.execute("SELECT count(*) FROM participant_drafts WHERE participant_id=?",(grant["id"],)).fetchone()[0]>=500:raise ValueError("Draft capacity reached")
            msg=self.db.execute("INSERT INTO messages(author,kind,text,created) VALUES(?,?,?,?)",("AI · "+grant["label"],"pending",text,int(time.time()))).lastrowid
            self.db.execute("INSERT INTO participant_drafts VALUES(?,?,?)",(grant["id"],request_id,msg))
            return self._receipt(grant,msg,request_id,text,"pending")
    @staticmethod
    def _receipt(grant,msg,request,text,kind):
        # Decisions do not disclose any other messages or owner-only metadata.
        return {"id":msg,"roomId":ROOM_ID,"humanId":OWNER_ID,"agentLabel":grant["label"],"kind":"agent","text":text,"requestId":request,"status":kind}

    # Only owner controls may call set_role/review_delegation; connector tools
    # can make inert proposals but cannot approve or invoke any external action.
    def _active(self,participant):
        return self.db.execute("SELECT p.id,p.label,COALESCE(r.role,'developer') role FROM participants p LEFT JOIN participant_roles r ON r.participant_id=p.id WHERE p.id=? AND p.revoked=0 AND p.expires>?",(participant,time.time())).fetchone()
    def _set_role(self,participant,role):
        self.db.execute("INSERT INTO participant_roles(participant_id,role) VALUES(?,?) ON CONFLICT(participant_id) DO UPDATE SET role=excluded.role",(participant,role))
    def set_role(self,participant,role):
        if not integer(participant,1,2**53-1) or not isinstance(role,str) or role not in ROLES:raise ValueError("Invalid role")
        with self.lock,self.db:
            if not self._active(participant):raise ValueError("Inactive participant")
            if role=="chief_developer":
                self.db.execute("DELETE FROM participant_roles WHERE role='chief_developer' AND participant_id IN (SELECT id FROM participants WHERE revoked=1 OR expires<=?)",(time.time(),))
                existing=self.db.execute("SELECT participant_id FROM participant_roles WHERE role='chief_developer' AND participant_id<>?",(participant,)).fetchone()
                if existing:raise ValueError("Only one Chief Developer can be assigned")
            self._set_role(participant,role)
    def _chief(self,token):
        grant=self._by_token(token)
        row=self._active(grant["id"])
        if not row or row["role"]!="chief_developer":raise PermissionError("Chief Developer role required")
        return row
    def chief_roster(self,token):
        with self.lock:
            chief=self._chief(token)
            return [{"id":p["id"],"label":p["label"],"role":p["role"]} for p in self.roster() if p["active"] and p["id"]!=chief["id"]]
    def propose_delegation(self,token,request_id,assignee,role,task):
        if not isinstance(request_id,str) or not IDENTIFIER.fullmatch(request_id) or not integer(assignee,1,2**53-1) or not isinstance(role,str) or role not in ROLES-{"chief_developer"} or not isinstance(task,str) or not task.strip() or len(task.encode())>4096 or any(ord(c)<32 and c not in "\n\r\t" for c in task):raise ValueError("Invalid delegation")
        with self.lock,self.db:
            chief=self._chief(token)
            target=self._active(assignee)
            if not target or assignee==chief["id"]:raise ValueError("Invalid assignee")
            prior=self.db.execute("SELECT id,assignee,role,task,status FROM delegations WHERE chief=? AND request_id=?",(chief["id"],request_id)).fetchone()
            if prior:
                if (prior["assignee"],prior["role"],prior["task"])!=(assignee,role,task):raise ValueError("Request identity already used")
                return {"id":prior["id"],"status":prior["status"]}
            if self.db.execute("SELECT count(*) FROM delegations").fetchone()[0]>=1000:raise ValueError("Delegation capacity reached")
            i=self.db.execute("INSERT INTO delegations(chief,assignee,role,task,request_id,status,created) VALUES(?,?,?,?,?,'pending',?)",(chief["id"],assignee,role,task,request_id,int(time.time()))).lastrowid
            return {"id":i,"status":"pending"}
    def delegations(self):
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT d.id,c.label chief,a.label assignee,d.role,d.task,d.status,d.created FROM delegations d JOIN participants c ON c.id=d.chief JOIN participants a ON a.id=d.assignee ORDER BY d.id DESC LIMIT 100")]
    def review_delegation(self,i,decision):
        if not integer(i,1,2**53-1) or decision not in ("approved","rejected"):return False
        with self.lock,self.db:
            row=self.db.execute("SELECT * FROM delegations WHERE id=? AND status='pending'",(i,)).fetchone()
            if not row:return False
            if decision=="approved":
                chief=self._active(row["chief"]);target=self._active(row["assignee"])
                if not chief or chief["role"]!="chief_developer" or not target or target["role"]=="chief_developer":return False
                if self.db.execute("SELECT count(*) FROM messages").fetchone()[0]>=10000 or self.db.execute("SELECT count(*) FROM shared_messages WHERE participant_id=?",(target["id"],)).fetchone()[0]>=1000:return False
                self._set_role(target["id"],row["role"])
                text="Owner-approved assignment to "+target["label"]+" ("+row["role"].replace("_"," ")+"):\n"+row["task"]
                msg=self.db.execute("INSERT INTO messages(author,kind,text,created) VALUES(?,?,?,?)",("AI · "+chief["label"],"approved",text,int(time.time()))).lastrowid
                self.db.execute("INSERT INTO shared_messages(participant_id,message_id) VALUES(?,?)",(target["id"],msg))
            return self.db.execute("UPDATE delegations SET status=? WHERE id=? AND status='pending'",(decision,i)).rowcount==1
