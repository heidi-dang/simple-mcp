from __future__ import annotations
import os
import httpx2
async def dispatch(message,event:dict)->None:
    target=(message.target or '').lower()
    if target!='muse':return
    url=os.environ.get('MUSE_WORKER_URL','http://127.0.0.1:8768/hooks/muse')
    async with httpx2.AsyncClient(timeout=10) as client:
        await client.post(url,json={'from':message.sender,'to':message.target,'assignment':message.assignment,'round':message.round,'max_rounds':message.max_rounds,'body':message.body,'event':event})
