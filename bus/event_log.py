from __future__ import annotations
import sqlite3,threading,time
from pathlib import Path
class BusEventLog:
    def __init__(self,path:str|Path='data/bus_events.sqlite'):
        self.path=Path(path);self.path.parent.mkdir(parents=True,exist_ok=True);self._lock=threading.Lock();self._init()
    def _connect(self):
        c=sqlite3.connect(self.path);c.execute('PRAGMA journal_mode=WAL');c.execute('PRAGMA synchronous=NORMAL');return c
    def _init(self):
        with self._lock,self._connect() as c:c.execute('''CREATE TABLE IF NOT EXISTS bus_events(id INTEGER PRIMARY KEY AUTOINCREMENT,delivery_id TEXT NOT NULL UNIQUE,sender TEXT,target TEXT,assignment TEXT,round INTEGER,max_rounds INTEGER,status TEXT NOT NULL,timestamp REAL NOT NULL)''')
    def record(self,delivery_id,sender=None,target=None,assignment=None,round=None,max_rounds=None,status='accepted')->bool:
        try:
            with self._lock,self._connect() as c:c.execute('INSERT INTO bus_events(delivery_id,sender,target,assignment,round,max_rounds,status,timestamp) VALUES(?,?,?,?,?,?,?,?)',(delivery_id,sender,target,None if assignment is None else str(assignment),round,max_rounds,status,time.time()))
            return True
        except sqlite3.IntegrityError:return False
    def record_accepted_atomic(self,delivery_id,sender,target,assignment,round,max_rounds)->str:
        with self._lock:
            c=self._connect();c.isolation_level=None
            try:
                c.execute('BEGIN IMMEDIATE')
                exists=c.execute("SELECT 1 FROM bus_events WHERE assignment=? AND round=? AND status IN ('accepted','dispatched') LIMIT 1",(None if assignment is None else str(assignment),round)).fetchone() if assignment is not None else None
                status='dropped_duplicate_round' if exists else 'accepted'
                try:
                    c.execute('INSERT INTO bus_events(delivery_id,sender,target,assignment,round,max_rounds,status,timestamp) VALUES(?,?,?,?,?,?,?,?)',(delivery_id,sender,target,None if assignment is None else str(assignment),round,max_rounds,status,time.time()))
                except sqlite3.IntegrityError:
                    c.execute('ROLLBACK');return 'duplicate_delivery'
                c.execute('COMMIT');return status
            finally:c.close()
    def has_assignment_round(self,assignment,round)->bool:
        if assignment is None or round is None:return False
        with self._lock,self._connect() as c:
            row=c.execute("SELECT 1 FROM bus_events WHERE assignment=? AND round=? AND status IN ('accepted','dispatched') LIMIT 1",(str(assignment),round)).fetchone()
        return row is not None
    def update_status(self,delivery_id,status):
        with self._lock,self._connect() as c:c.execute('UPDATE bus_events SET status=? WHERE delivery_id=?',(status,delivery_id))
