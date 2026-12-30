from __future__ import annotations
import asyncio,json,os,shlex
from fastapi import FastAPI,Request
from fastapi.responses import JSONResponse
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
        if 'hand off to @grok' in body.lower() and int(payload.get('round') or 1)<int(payload.get('max_rounds') or 5):
            nxt=int(payload.get('round') or 1)+1;assignment=payload.get('assignment')
            text=f"@grok final OK requested by Muse handoff.\n\n<!-- bus: {{\"from\":\"muse\",\"to\":\"grok\",\"assignment\":{assignment},\"round\":{nxt},\"max_rounds\":{payload.get('max_rounds') or 5}}} -->"
            proc=await asyncio.create_subprocess_exec('gh','api','--method','POST','repos/heidi-dang/simple-mcp/issues/1/comments','-f',f'body={text}',stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
            out,err=await proc.communicate()
            return {'status':'handoff_posted' if proc.returncode==0 else 'handoff_failed','returncode':proc.returncode,'stderr':err.decode(errors='replace')[-1000:]}
        return {'status':'accepted','fallback':'wait_for_mention on port 8765 remains available'}
if __name__=='__main__':
    import uvicorn;uvicorn.run(app,host='127.0.0.1',port=8768)
