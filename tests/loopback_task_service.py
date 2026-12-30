"""Disposable non-executing loopback task metadata service for boundary tests."""
from __future__ import annotations
import hashlib, json, os, secrets, sqlite3, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

MAX_BODY=4096; MAX_TITLE=128; MAX_RECORDS=50; MAX_ACTIVE=5; MAX_RATE=60; TTL_SECONDS=86400

class Service:
    def __init__(self, db_path):
        if os.environ.get("TASK_SERVICE_PUBLIC_MODE")=="1" or os.environ.get("TASK_SERVICE_ENABLED")!="1":
            raise RuntimeError("task service disabled by default")
        self.db_path=Path(db_path); self.rates={}; self.lock=threading.Lock()
        db=self.db(); db.executescript("""
        CREATE TABLE IF NOT EXISTS grants(id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, expires INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, owner TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, event TEXT NOT NULL, caller_hash TEXT NOT NULL, task_hash TEXT NOT NULL, created INTEGER NOT NULL);
        """)
        now=int(time.time())
        expired=db.execute("SELECT id,owner FROM tasks WHERE expires<=?",(now,)).fetchall()
        abandoned=db.execute("SELECT id,owner FROM tasks WHERE expires>? AND status='working'",(now,)).fetchall()
        db.execute("DELETE FROM tasks WHERE expires<=?",(now,))
        db.execute("UPDATE tasks SET status='failed' WHERE status='working'")
        db.commit(); db.close()
        for row in expired: self.audit("expired_cleanup",row["owner"],row["id"])
        for row in abandoned: self.audit("abandoned_terminalized",row["owner"],row["id"])
    def db(self):
        db=sqlite3.connect(self.db_path); db.row_factory=sqlite3.Row; return db
    def audit(self,event,caller,task=""):
        db=self.db(); db.execute("INSERT INTO audit(event,caller_hash,task_hash,created) VALUES(?,?,?,?)",(event,hashlib.sha256(caller.encode()).hexdigest()[:16],hashlib.sha256(task.encode()).hexdigest()[:16],int(time.time()))); db.commit(); db.close()
    def auth(self,header):
        if not header or not header.startswith("Bearer "): return None
        digest=hashlib.sha256(header[7:].encode()).hexdigest(); db=self.db(); row=db.execute("SELECT * FROM grants WHERE token_hash=?",(digest,)).fetchone(); db.close()
        if not row or row["revoked"] or row["expires"]<=int(time.time()): return None
        now=time.time(); recent=[t for t in self.rates.get(row["id"],[]) if now-t<60]
        if len(recent)>=MAX_RATE: return None
        recent.append(now); self.rates[row["id"]]=recent; return row["id"]

def create_server(db_path,port=0):
    service=Service(db_path)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def send_json(self,status,data):
            raw=json.dumps(data).encode(); self.send_response(status); self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(raw))); self.end_headers(); self.wfile.write(raw)
        def caller(self):
            caller=service.auth(self.headers.get("Authorization"))
            if not caller: service.audit("denied","unknown"); self.send_json(401,{"ok":False})
            return caller
        def do_GET(self):
            path=urlsplit(self.path).path
            if path=="/healthz": return self.send_json(200,{"ok":True})
            caller=self.caller()
            if not caller: return
            if not path.startswith("/tasks/"): return self.send_json(404,{"ok":False})
            task_id=path.split("/")[2]; db=service.db(); row=db.execute("SELECT * FROM tasks WHERE id=? AND owner=?",(task_id,caller)).fetchone(); db.close()
            if not row or row["expires"]<=int(time.time()): service.audit("denied",caller,task_id); return self.send_json(404,{"ok":False})
            service.audit("retrieved",caller,task_id); return self.send_json(200,dict(row))
        def do_POST(self):
            path=urlsplit(self.path).path; caller=self.caller()
            if not caller: return
            length=int(self.headers.get("Content-Length","0"))
            if length<0 or length>MAX_BODY: return self.send_json(413,{"ok":False})
            raw=self.rfile.read(length)
            if path=="/tasks":
                try: title=json.loads(raw or b"{}").get("title","")
                except Exception: return self.send_json(400,{"ok":False})
                if not isinstance(title,str) or not title or len(title)>MAX_TITLE: return self.send_json(400,{"ok":False})
                db=service.db(); db.execute("BEGIN IMMEDIATE"); total=db.execute("SELECT count(*) FROM tasks WHERE owner=?",(caller,)).fetchone()[0]; active=db.execute("SELECT count(*) FROM tasks WHERE owner=? AND status='working'",(caller,)).fetchone()[0]
                if total>=MAX_RECORDS or active>=MAX_ACTIVE: db.rollback(); db.close(); service.audit("denied",caller); return self.send_json(429,{"ok":False})
                now=int(time.time()); task_id="task_"+secrets.token_urlsafe(18)
                db.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?)",(task_id,caller,title,"working",now,now+TTL_SECONDS)); db.commit(); db.close(); service.audit("created",caller,task_id)
                return self.send_json(201,{"id":task_id,"status":"working","expires":now+TTL_SECONDS})
            if path.startswith("/tasks/") and path.endswith("/update"):
                try: title=json.loads(raw or b"{}").get("title","")
                except Exception: return self.send_json(400,{"ok":False})
                if not isinstance(title,str) or not title or len(title)>MAX_TITLE: return self.send_json(400,{"ok":False})
                task_id=path.split("/")[2]; db=service.db(); cur=db.execute("UPDATE tasks SET title=? WHERE id=? AND owner=? AND status='working' AND expires>?",(title,task_id,caller,int(time.time()))); db.commit(); changed=cur.rowcount; db.close()
                if not changed: service.audit("denied",caller,task_id); return self.send_json(404,{"ok":False})
                service.audit("updated",caller,task_id); return self.send_json(200,{"id":task_id,"title":title,"status":"working"})
            if path.startswith("/tasks/") and path.endswith("/cancel"):
                task_id=path.split("/")[2]; db=service.db(); cur=db.execute("UPDATE tasks SET status='cancelled' WHERE id=? AND owner=? AND status='working' AND expires>?",(task_id,caller,int(time.time()))); db.commit(); changed=cur.rowcount; db.close()
                if not changed: service.audit("denied",caller,task_id); return self.send_json(404,{"ok":False})
                service.audit("cancelled",caller,task_id); return self.send_json(200,{"id":task_id,"status":"cancelled"})
            if path.startswith("/tasks/") and path.endswith("/complete"):
                task_id=path.split("/")[2]; db=service.db(); cur=db.execute("UPDATE tasks SET status='completed' WHERE id=? AND owner=? AND status='working' AND expires>?",(task_id,caller,int(time.time()))); db.commit(); changed=cur.rowcount; db.close()
                if not changed: return self.send_json(404,{"ok":False})
                service.audit("terminal",caller,task_id); return self.send_json(200,{"id":task_id,"status":"completed"})
            return self.send_json(404,{"ok":False})
    server=ThreadingHTTPServer(("127.0.0.1",port),Handler); server.service=service; return server

if __name__=="__main__":
    import sys
    server=create_server(sys.argv[1],int(sys.argv[2])); print(server.server_address[1],flush=True); server.serve_forever()
