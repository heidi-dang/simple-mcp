import hashlib,json,os,sqlite3,subprocess,sys,tempfile,threading,time,unittest,urllib.error,urllib.request
from unittest import mock
from pathlib import Path
import loopback_task_service as svc

class LoopbackTaskServiceTests(unittest.TestCase):
    def setUp(self):
        os.environ["TASK_SERVICE_ENABLED"]="1"
        self.tmp=tempfile.TemporaryDirectory(); self.db=Path(self.tmp.name)/"grants.sqlite"
        conn=sqlite3.connect(self.db); conn.execute("CREATE TABLE grants(id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, expires INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)")
        now=int(time.time())
        for ident,token,expires,revoked in [("alice","alice-token",now+3600,0),("bob","bob-token",now+3600,0),("revoked","revoked-token",now+3600,1),("expired","expired-token",now-1,0)]:
            conn.execute("INSERT INTO grants VALUES(?,?,?,?)",(ident,hashlib.sha256(token.encode()).hexdigest(),expires,revoked))
        conn.commit(); conn.close()
        self.server=svc.create_server(self.db); self.thread=threading.Thread(target=self.server.serve_forever,daemon=True); self.thread.start(); self.base=f"http://127.0.0.1:{self.server.server_address[1]}"
    def tearDown(self): self.server.shutdown(); self.server.server_close(); self.tmp.cleanup()
    def req(self,path,token=None,data=None):
        headers={"Content-Type":"application/json"}
        if token: headers["Authorization"]=f"Bearer {token}"
        request=urllib.request.Request(self.base+path,data=json.dumps(data).encode() if data is not None else None,headers=headers,method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(request,timeout=5) as r: return r.status,json.loads(r.read())
        except urllib.error.HTTPError as e: return e.code,json.loads(e.read())
    def test_http_grants_isolation_limits_audit_and_completion(self):
        self.assertEqual(self.req("/healthz")[0],200)
        for token in (None,"wrong","revoked-token","expired-token"):
            self.assertEqual(self.req("/tasks",token,{"title":"benign"})[0],401)
        status,created=self.req("/tasks","alice-token",{"title":"benign"}); self.assertEqual(status,201)
        self.assertEqual(self.req(f"/tasks/{created['id']}","bob-token")[0],404)
        self.assertEqual(self.req(f"/tasks/{created['id']}","alice-token")[1]["status"],"working")
        self.assertEqual(self.req("/tasks","alice-token",{"title":"x"*129})[0],400)
        self.assertEqual(self.req(f"/tasks/{created['id']}/complete","alice-token",{})[1]["status"],"completed")
        conn=sqlite3.connect(self.db); audit=conn.execute("SELECT event,caller_hash,task_hash FROM audit").fetchall(); conn.close()
        self.assertTrue({"created","retrieved","terminal","denied"} <= {r[0] for r in audit})
        self.assertNotIn("alice-token",str(audit)); self.assertNotIn(created["id"],str(audit))
    def test_public_mode_denied_and_no_executor_imports(self):
        with mock.patch.dict(os.environ,{"TASK_SERVICE_PUBLIC_MODE":"1"}):
            with self.assertRaises(RuntimeError): svc.create_server(self.db)
        source=Path(svc.__file__).read_text()
        for forbidden in ("subprocess","os.system","Popen","run_command","opencode"):
            self.assertNotIn(forbidden,source)
    def test_process_restart_persists_and_terminalizes_abandoned(self):
        status,created=self.req("/tasks","alice-token",{"title":"persist"}); self.assertEqual(status,201)
        self.server.shutdown(); self.server.server_close()
        proc=subprocess.Popen([sys.executable,"-B",str(Path(svc.__file__)),str(self.db),"0"],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,env={**os.environ,"TASK_SERVICE_ENABLED":"1"})
        try:
            port=int(proc.stdout.readline()); self.base=f"http://127.0.0.1:{port}"
            status,row=self.req(f"/tasks/{created['id']}","alice-token")
            self.assertEqual(status,200); self.assertEqual(row["status"],"failed")
        finally:
            proc.terminate(); proc.wait(timeout=5); proc.stdout.close()


class LoopbackCycle2Tests(LoopbackTaskServiceTests):
    def test_update_cancel_denial_concurrency_rate_ttl(self):
        status,created=self.req("/tasks","alice-token",{"title":"before"}); self.assertEqual(status,201)
        self.assertEqual(self.req(f"/tasks/{created['id']}/update","bob-token",{"title":"no"})[0],404)
        self.assertEqual(self.req(f"/tasks/{created['id']}/update","alice-token",{"title":"after"})[1]["title"],"after")
        self.assertEqual(self.req(f"/tasks/{created['id']}","alice-token")[1]["title"],"after")
        self.assertEqual(self.req(f"/tasks/{created['id']}/cancel","bob-token",{})[0],404)
        self.assertEqual(self.req(f"/tasks/{created['id']}/cancel","alice-token",{})[1]["status"],"cancelled")
        # Simultaneous inert creates cannot exceed active limit.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=10) as pool:
            results=list(pool.map(lambda i:self.req("/tasks","bob-token",{"title":f"inert-{i}"})[0],range(10)))
        self.assertEqual(results.count(201),svc.MAX_ACTIVE)
        self.assertEqual(results.count(429),10-svc.MAX_ACTIVE)
        # Rate bound is enforced in fixture service.
        self.server.service.rates["alice"]=[time.time()]*svc.MAX_RATE
        self.assertEqual(self.req("/tasks","alice-token",{"title":"rate"})[0],401)
        self.server.service.rates["alice"]=[]
        # TTL expiry denies retrieval and restart cleanup removes it.
        status,expiring=self.req("/tasks","alice-token",{"title":"ttl"}); self.assertEqual(status,201)
        conn=sqlite3.connect(self.db); conn.execute("UPDATE tasks SET expires=? WHERE id=?",(int(time.time())-1,expiring["id"])); conn.commit(); conn.close()
        self.assertEqual(self.req(f"/tasks/{expiring['id']}","alice-token")[0],404)
        conn=sqlite3.connect(self.db); events={r[0] for r in conn.execute("SELECT event FROM audit")}; conn.close()
        self.assertTrue({"created","retrieved","updated","cancelled","denied"} <= events)


class LoopbackFinalCycleTests(unittest.TestCase):
    def setUp(self):
        os.environ["TASK_SERVICE_ENABLED"]="1"
        self.tmp=tempfile.TemporaryDirectory(); self.db=Path(self.tmp.name)/"grants.sqlite"
        conn=sqlite3.connect(self.db); conn.execute("CREATE TABLE grants(id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, expires INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)")
        now=int(time.time())
        for ident,token,expires,revoked in [("alice","alice-token",now+3600,0),("revoked","revoked-token",now+3600,1),("expired","expired-token",now-1,0)]:
            conn.execute("INSERT INTO grants VALUES(?,?,?,?)",(ident,hashlib.sha256(token.encode()).hexdigest(),expires,revoked))
        conn.commit(); conn.close()
        self.server=svc.create_server(self.db); self.thread=threading.Thread(target=self.server.serve_forever,daemon=True); self.thread.start(); self.base=f"http://127.0.0.1:{self.server.server_address[1]}"
    def tearDown(self): self.server.shutdown(); self.server.server_close(); self.tmp.cleanup()
    def req(self,path,token=None,data=None):
        headers={"Content-Type":"application/json"}
        if token: headers["Authorization"]=f"Bearer {token}"
        request=urllib.request.Request(self.base+path,data=json.dumps(data).encode() if data is not None else None,headers=headers,method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(request,timeout=5) as r: return r.status,json.loads(r.read())
        except urllib.error.HTTPError as e: return e.code,json.loads(e.read())
    def test_operation_wide_denial_terminal_and_bounds(self):
        status,created=self.req("/tasks","alice-token",{"title":"benign"}); self.assertEqual(status,201)
        ops=[("/tasks",{"title":"x"}),(f"/tasks/{created['id']}",None),(f"/tasks/{created['id']}/update",{"title":"x"}),(f"/tasks/{created['id']}/cancel",{}),(f"/tasks/{created['id']}/complete",{})]
        for token in ("revoked-token","expired-token",None):
            for path,data in ops: self.assertEqual(self.req(path,token,data)[0],401)
        # Expired record denied on every applicable operation.
        conn=sqlite3.connect(self.db); conn.execute("UPDATE tasks SET expires=? WHERE id=?",(int(time.time())-1,created["id"])); conn.commit(); conn.close()
        for path,data in ops[1:]: self.assertEqual(self.req(path,"alice-token",data)[0],404)
        # Retained cap and bounded rate accumulation.
        with mock.patch.object(svc,"MAX_RECORDS",1):
            self.assertEqual(self.req("/tasks","alice-token",{"title":"cap"})[0],429)
        self.server.service.rates["alice"]=[time.time()]*1000
        self.assertEqual(self.req("/tasks","alice-token",{"title":"rate"})[0],401)
        self.assertLessEqual(len(self.server.service.rates["alice"]),1000)
        self.server.service.rates["alice"]=[]
        # Terminal retrieval.
        status,done=self.req("/tasks","alice-token",{"title":"done"}); self.assertEqual(status,201)
        self.req(f"/tasks/{done['id']}/complete","alice-token",{})
        self.assertEqual(self.req(f"/tasks/{done['id']}","alice-token")[1]["status"],"completed")
    def test_default_disabled_public_denial_and_abrupt_restart_cleanup(self):
        with mock.patch.dict(os.environ,{},clear=True):
            with self.assertRaises(RuntimeError): svc.create_server(self.db)
        with mock.patch.dict(os.environ,{"TASK_SERVICE_ENABLED":"1","TASK_SERVICE_PUBLIC_MODE":"1"}):
            with self.assertRaises(RuntimeError): svc.create_server(self.db)
        status,abandoned=self.req("/tasks","alice-token",{"title":"abandoned"}); self.assertEqual(status,201)
        status,expired=self.req("/tasks","alice-token",{"title":"expired"}); self.assertEqual(status,201)
        conn=sqlite3.connect(self.db); conn.execute("UPDATE tasks SET expires=? WHERE id=?",(int(time.time())-1,expired["id"])); conn.commit(); conn.close()
        self.server.shutdown(); self.server.server_close()
        proc=subprocess.Popen([sys.executable,"-B",str(Path(svc.__file__)),str(self.db),"0"],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,env={**os.environ,"TASK_SERVICE_ENABLED":"1"})
        try:
            self.base=f"http://127.0.0.1:{int(proc.stdout.readline())}"
            self.assertEqual(self.req(f"/tasks/{abandoned['id']}","alice-token")[1]["status"],"failed")
            self.assertEqual(self.req(f"/tasks/{expired['id']}","alice-token")[0],404)
            proc.kill(); proc.wait(timeout=5)
        finally:
            if proc.poll() is None: proc.kill(); proc.wait(timeout=5)
            proc.stdout.close()


class LoopbackEvidenceCycleTests(LoopbackFinalCycleTests):
    def test_ordinary_http_rate_accumulation_is_bounded(self):
        status,created=self.req("/tasks","alice-token",{"title":"rate"}); self.assertEqual(status,201)
        with mock.patch.object(svc,"MAX_RATE",3):
            self.server.service.rates.clear()
            codes=[self.req(f"/tasks/{created['id']}","alice-token")[0] for _ in range(5)]
        self.assertEqual(codes,[200,200,200,401,401])
        self.assertEqual(len(self.server.service.rates["alice"]),3)

    def test_sigkill_restart_expired_row_removed_and_audit_coverage(self):
        status,abandoned=self.req("/tasks","alice-token",{"title":"abandoned"}); self.assertEqual(status,201)
        status,expired=self.req("/tasks","alice-token",{"title":"expired"}); self.assertEqual(status,201)
        self.req(f"/tasks/{abandoned['id']}/update","alice-token",{"title":"updated"})
        conn=sqlite3.connect(self.db); conn.execute("UPDATE tasks SET expires=? WHERE id=?",(int(time.time())-1,expired["id"])); conn.commit(); conn.close()
        self.server.shutdown(); self.server.server_close()
        env={**os.environ,"TASK_SERVICE_ENABLED":"1"}
        proc=subprocess.Popen([sys.executable,"-B",str(Path(svc.__file__)),str(self.db),"0"],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,env=env)
        try:
            self.base=f"http://127.0.0.1:{int(proc.stdout.readline())}"
            self.assertEqual(self.req("/healthz")[0],200)
            proc.kill(); proc.wait(timeout=5)
            self.assertEqual(proc.returncode,-9)
        finally:
            if proc.poll() is None: proc.kill(); proc.wait(timeout=5)
            proc.stdout.close()
        proc=subprocess.Popen([sys.executable,"-B",str(Path(svc.__file__)),str(self.db),"0"],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,env=env)
        try:
            self.base=f"http://127.0.0.1:{int(proc.stdout.readline())}"
            self.assertEqual(self.req(f"/tasks/{abandoned['id']}","alice-token")[1]["status"],"failed")
            self.assertEqual(self.req(f"/tasks/{expired['id']}","alice-token")[0],404)
        finally:
            proc.terminate(); proc.wait(timeout=5); proc.stdout.close()
        conn=sqlite3.connect(self.db)
        self.assertIsNone(conn.execute("SELECT id FROM tasks WHERE id=?",(expired["id"],)).fetchone())
        events={r[0] for r in conn.execute("SELECT event FROM audit")}; conn.close()
        self.assertTrue({"created","updated","retrieved","denied"} <= events)


class LoopbackFinalEvidenceTests(LoopbackFinalCycleTests):
    def test_create_in_first_process_kill_restart_startup_audit_and_simultaneous_bound(self):
        self.server.shutdown(); self.server.server_close()
        env={**os.environ,"TASK_SERVICE_ENABLED":"1"}
        proc=subprocess.Popen([sys.executable,"-B",str(Path(svc.__file__)),str(self.db),"0"],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,env=env)
        try:
            self.base=f"http://127.0.0.1:{int(proc.stdout.readline())}"
            status,active=self.req("/tasks","alice-token",{"title":"active-in-first"}); self.assertEqual(status,201)
            status,expired=self.req("/tasks","alice-token",{"title":"expired-in-first"}); self.assertEqual(status,201)
            conn=sqlite3.connect(self.db); conn.execute("UPDATE tasks SET expires=? WHERE id=?",(int(time.time())-1,expired["id"])); conn.commit(); conn.close()
            proc.kill(); proc.wait(timeout=5); self.assertEqual(proc.returncode,-9)
        finally:
            if proc.poll() is None: proc.kill(); proc.wait(timeout=5)
            proc.stdout.close()
            if proc.stdout: proc.stdout.close()
        proc=subprocess.Popen([sys.executable,"-B",str(Path(svc.__file__)),str(self.db),"0"],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,env=env)
        try:
            self.base=f"http://127.0.0.1:{int(proc.stdout.readline())}"
            self.assertEqual(self.req(f"/tasks/{active['id']}","alice-token")[1]["status"],"failed")
            self.assertEqual(self.req(f"/tasks/{expired['id']}","alice-token")[0],404)
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=10) as pool:
                codes=list(pool.map(lambda i:self.req("/tasks","alice-token",{"title":f"sim-{i}"})[0],range(10)))
            self.assertEqual(codes.count(201),svc.MAX_ACTIVE)
            self.assertEqual(codes.count(429),10-svc.MAX_ACTIVE)
        finally:
            proc.terminate(); proc.wait(timeout=5); proc.stdout.close()
            if proc.stdout: proc.stdout.close()
        conn=sqlite3.connect(self.db)
        self.assertIsNone(conn.execute("SELECT id FROM tasks WHERE id=?",(expired["id"],)).fetchone())
        self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id=?",(active["id"],)).fetchone()[0],"failed")
        events={r[0] for r in conn.execute("SELECT event FROM audit")}; conn.close()
        self.assertTrue({"expired_cleanup","abandoned_terminalized","created","retrieved","denied"} <= events)
