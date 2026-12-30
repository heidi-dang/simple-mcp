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
    def send(body,delivery='d1',author='heidi-dang',valid=True,event='issue_comment',repo='heidi-dang/simple-mcp',pr=1):
        payload={'action':'created','repository':{'full_name':repo},'comment':{'body':body,'user':{'login':author}},'issue':{'number':pr}}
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
    r=send(format_bus_message('dot','muse','wrong repo',9,1),delivery='d6',repo='evil/repo');assert r.json()['reason']=='wrong_repository',r.text
    r=send(format_bus_message('dot','muse','wrong pr',9,1),delivery='d7',pr=2);assert r.json()['reason']=='wrong_pr',r.text
    r=send(format_bus_message('dot','muse','wrong author',9,1),delivery='d8',author='someone-else');assert r.json()['reason']=='unauthorized_sender',r.text
    r=send(format_bus_message('dot','muse','cap',9,61,99),delivery='d9');assert r.json()['reason']=='round_cutoff',r.text
    assert format_bus_message('muse','dot','body',5,2).endswith('-->') and format_bus_message('muse','dot','body',5,2).startswith('body')
    assert len(dispatched)==1
    os.environ['GITHUB_TOKEN']='test-token';os.environ.pop('LOOP_TEST_MODE',None)
    from workers import muse_worker
    worker_client=TestClient(muse_worker.app)
    r=worker_client.post('/hooks/muse',json={'from':'dot','assignment':12,'round':1,'max_rounds':60,'body':'deep debate'})
    assert r.json()['status']=='accepted_no_auto_reply',r.text
print('PR bus tests passed: valid HMAC, invalid HMAC 401, duplicate delivery/round drop, self-echo drop, boundary rejection, max_rounds cap, terminal footer, round>60 cutoff')
