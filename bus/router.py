from __future__ import annotations
import base64,hashlib,hmac,json,os,secrets,time
from pathlib import Path
import httpx
DEFAULT_GROK_WEBHOOK_URL='https://api2.cursor.sh/automations/webhook/2f8d91aa-d2a0-566b-b2af-824be80289f4'
DEFAULT_GROK_SECRET_FILE='/home/asus/.config/ai-workflow-chat/grok-webhook.secret'
async def dispatch(message,event:dict)->None:
    target=(message.target or '').lower().lstrip('@')
    payload={'from':message.sender,'to':message.target,'assignment':message.assignment,'round':message.round,'max_rounds':message.max_rounds,'body':message.body,'event':event}
    async with httpx.AsyncClient(timeout=10) as client:
        if target=='muse':
            await client.post(os.environ.get('MUSE_WORKER_URL','http://127.0.0.1:8768/hooks/muse'),json=payload);return
        if target=='grok':
            url=os.environ.get('GROK_HOOK_URL') or os.environ.get('GROK_WEBHOOK_URL') or DEFAULT_GROK_WEBHOOK_URL
            body=json.dumps({'name':'workflow.grok_mention','data':payload},separators=(',',':')).encode()
            headers={'Content-Type':'application/json'}
            secret_file=Path(os.environ.get('GROK_WEBHOOK_SECRET_FILE',DEFAULT_GROK_SECRET_FILE))
            if secret_file.is_file():
                secret=secret_file.read_text().strip();key=base64.b64decode(secret[6:]) if secret.startswith('whsec_') else secret.encode();event_id='msg_'+secrets.token_urlsafe(18);timestamp=str(int(time.time()));sig=base64.b64encode(hmac.new(key,f'{event_id}.{timestamp}.'.encode()+body,hashlib.sha256).digest()).decode();headers.update({'webhook-id':event_id,'webhook-timestamp':timestamp,'webhook-signature':'v1,'+sig})
            await client.post(url,content=body,headers=headers)
