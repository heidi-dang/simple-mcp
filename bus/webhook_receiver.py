from __future__ import annotations
import hashlib,hmac,json,os
from fastapi import BackgroundTasks,FastAPI,Request
from fastapi.responses import JSONResponse
from .event_log import BusEventLog
from .protocol import parse_bus_message
from . import router
app=FastAPI(title='GitHub PR Agent Bus Receiver')
log=BusEventLog(os.environ.get('BUS_EVENTS_DB','data/bus_events.sqlite'))
def valid_signature(raw:bytes,header:str|None)->bool:
    secret=os.environ.get('GITHUB_WEBHOOK_SECRET','')
    if not secret or not header or not header.startswith('sha256='):return False
    expected='sha256='+hmac.new(secret.encode(),raw,hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected,header)
@app.get('/healthz')
async def healthz():return {'ok':True}
@app.post('/webhooks/github')
async def github_webhook(request:Request,background:BackgroundTasks):
    raw=await request.body()
    if not valid_signature(raw,request.headers.get('x-hub-signature-256')):return JSONResponse({'error':'invalid signature'},status_code=401)
    event=request.headers.get('x-github-event','');delivery=request.headers.get('x-github-delivery','')
    if event=='ping':return {'ok':True,'event':'ping'}
    if event!='issue_comment':return JSONResponse({'status':'ignored','reason':'unsupported_event'},status_code=202)
    try:payload=json.loads(raw)
    except ValueError:return JSONResponse({'error':'invalid json'},status_code=400)
    if payload.get('action')!='created':return JSONResponse({'status':'ignored','reason':'unsupported_action'},status_code=202)
    comment=payload.get('comment') or {};author=((comment.get('user') or {}).get('login') or '');message=parse_bus_message(comment.get('body') or '')
    if not delivery:return JSONResponse({'error':'missing delivery id'},status_code=400)
    if message is None:
        log.record(delivery,author,None,None,None,None,'ignored_no_bus_metadata');return JSONResponse({'status':'ignored','reason':'no_bus_metadata'},status_code=202)
    if message.sender==message.target or (message.sender in {'muse','grok'} and message.target in {'human','dot'}):
        inserted=log.record(delivery,message.sender,message.target,message.assignment,message.round,message.max_rounds,'dropped_self_echo')
        return JSONResponse({'status':'dropped' if inserted else 'duplicate','reason':'self_echo'},status_code=202)
    if log.has_assignment_round(message.assignment,message.round):
        inserted=log.record(delivery,message.sender,message.target,message.assignment,message.round,message.max_rounds,'dropped_duplicate_round')
        return JSONResponse({'status':'duplicate' if inserted else 'duplicate','reason':'duplicate_round'},status_code=202)
    if message.round>message.max_rounds:
        inserted=log.record(delivery,message.sender,message.target,message.assignment,message.round,message.max_rounds,'dropped_round_cutoff')
        return JSONResponse({'status':'dropped' if inserted else 'duplicate','reason':'round_cutoff'},status_code=202)
    if not log.record(delivery,message.sender,message.target,message.assignment,message.round,message.max_rounds,'accepted'):
        return JSONResponse({'status':'duplicate'},status_code=202)
    background.add_task(router.dispatch,message,payload,delivery)
    return JSONResponse({'status':'accepted'},status_code=202)
if __name__=='__main__':
    import uvicorn;uvicorn.run(app,host='127.0.0.1',port=8767)
