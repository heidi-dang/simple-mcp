from __future__ import annotations
import hashlib,hmac,json,os,sys,tempfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
os.environ['GITHUB_WEBHOOK_SECRET']='test-secret';os.environ.pop('GITHUB_BOT_LOGIN',None)
with tempfile.TemporaryDirectory() as td:
    os.environ['BUS_EVENTS_DB']=str(Path(td)/'bus_events.sqlite')
    from fastapi.testclient import TestClient
    from bus import webhook_receiver,router
    from bus.protocol import format_bus_message
    dispatched=[]
    async def fake_dispatch(message,event,delivery_id=None):dispatched.append((message,event))
    router.dispatch=fake_dispatch
    client=TestClient(webhook_receiver.app)
    def send(body,delivery='d1',author='dot',valid=True,event='issue_comment'):
        payload={'action':'created','comment':{'body':body,'user':{'login':author}},'issue':{'number':1}}
        raw=json.dumps(payload).encode();sig='sha256='+hmac.new(b'test-secret',raw,hashlib.sha256).hexdigest()
        return client.post('/webhooks/github',content=raw,headers={'X-GitHub-Event':event,'X-GitHub-Delivery':delivery,'X-Hub-Signature-256':sig if valid else 'sha256=bad','Content-Type':'application/json'})
    assert client.post('/webhooks/github',content=b'{}',headers={'X-GitHub-Event':'ping','X-GitHub-Delivery':'ping','X-Hub-Signature-256':'sha256='+hmac.new(b'test-secret',b'{}',hashlib.sha256).hexdigest()}).status_code==200
    msg=format_bus_message('dot','muse','hello',assignment=1,round=1)
    r=send(msg);assert r.status_code==202 and r.json()['status']=='accepted',r.text
    assert len(dispatched)==1
    r=send(msg,valid=False);assert r.status_code==401,r.text
    r=send(msg);assert r.status_code==202 and r.json()['status']=='duplicate',r.text
    r=send(msg,delivery='d4',author='heidi-dang');assert r.status_code==202 and r.json()=={'status':'duplicate','reason':'duplicate_round'},r.text
    r=send(format_bus_message('muse','dot','echo',2,2),delivery='d2',author='heidi-dang');assert r.json()['reason']=='self_echo',r.text
    r=send(format_bus_message('grok','human','echo',3,2),delivery='d5',author='heidi-dang');assert r.json()['reason']=='self_echo',r.text
    r=send(format_bus_message('dot','muse','too far',1,6,5),delivery='d3');assert r.json()['reason']=='round_cutoff',r.text
    assert len(dispatched)==1
print('PR bus tests passed: valid HMAC, invalid HMAC 401, duplicate delivery/round drop, self-echo drop, round=6 cutoff')
