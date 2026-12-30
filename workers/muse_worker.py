from __future__ import annotations
import asyncio,json,os,shlex
from fastapi import FastAPI,Request
from fastapi.responses import JSONResponse
from bus.github_client import post_pr_comment
from bus.protocol import format_bus_message
app=FastAPI(title='Muse Agent Bus Worker')
_lock=asyncio.Lock()
@app.get('/healthz')
async def healthz():return {'ok':True,'busy':_lock.locked()}
@app.post('/hooks/muse')
async def muse_hook(request:Request):
    payload=await request.json()
    if _lock.locked():return JSONResponse({'status':'busy'},status_code=409)
    async with _lock:
        command=os.environ.get('MUSE_WORKER_COMMAND','').strip()
        if command:
            proc=await asyncio.create_subprocess_exec(*shlex.split(command),stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
            out,err=await proc.communicate(str(payload).encode())
            return {'status':'completed','returncode':proc.returncode,'stdout':out.decode(errors='replace')[-4000:],'stderr':err.decode(errors='replace')[-4000:]}
        body=str(payload.get('body') or '')
        if 'hand off to @grok' in body.lower() and int(payload.get('round') or 1)<min(int(payload.get('max_rounds') or 60),60):
            nxt=int(payload.get('round') or 1)+1;assignment=payload.get('assignment')
            text=format_bus_message('muse','grok','@grok final OK requested by Muse handoff.',assignment=assignment,round=nxt,max_rounds=min(int(payload.get('max_rounds') or 60),60))
            try:
                posted=await post_pr_comment(text);return {'status':'handoff_posted','comment_id':posted.get('id'),'url':posted.get('html_url')}
            except Exception as exc:
                return {'status':'handoff_failed','error':type(exc).__name__}
        sender=str(payload.get('from') or '').lower();rnd=int(payload.get('round') or 1);max_rounds=min(int(payload.get('max_rounds') or 60),60)
        if os.environ.get('LOOP_TEST_MODE','0')!='1':return {'status':'accepted_no_auto_reply','reason':'substantive Muse reply required'}
        if sender in {'dot','human'} and rnd<max_rounds and os.environ.get('GITHUB_TOKEN'):
            assignment=payload.get('assignment');target=sender
            text=format_bus_message('muse',target,f"@{target} Loop test round {rnd+1} — Muse received assignment {assignment}, round {rnd}. Ready for round {rnd+2} closure.",assignment=assignment,round=rnd+1,max_rounds=max_rounds)
            try:
                posted=await post_pr_comment(text);return {'status':'reply_posted','comment_id':posted.get('id'),'url':posted.get('html_url')}
            except Exception as exc:
                return {'status':'reply_failed','error':type(exc).__name__}
        return {'status':'accepted','fallback':'wait_for_mention on port 8765 remains available'}
if __name__=='__main__':
    import uvicorn;uvicorn.run(app,host='127.0.0.1',port=8768)
