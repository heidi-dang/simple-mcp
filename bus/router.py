from __future__ import annotations
import base64,hashlib,hmac,json,logging,os,secrets,time
from datetime import datetime,timezone
from pathlib import Path
import httpx
from .event_log import BusEventLog
from .github_client import post_pr_comment
from .protocol import format_bus_message
log=logging.getLogger('pr-bus-router')
DEFAULT_GROK_WEBHOOK_URL='https://api2.cursor.sh/automations/webhook/2f8d91aa-d2a0-566b-b2af-824be80289f4'
DEFAULT_GROK_SECRET_FILE='/home/asus/.config/ai-workflow-chat/grok-webhook.secret'
async def dispatch(message,event:dict,delivery_id:str|None=None)->None:
    target=(message.target or '').lower().lstrip('@')
    payload={'from':message.sender,'to':message.target,'assignment':message.assignment,'round':message.round,'max_rounds':min(message.max_rounds,60),'body':message.body,'event':event}
    status='failed'
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            if target=='muse':
                r=await client.post(os.environ.get('MUSE_WORKER_URL','http://127.0.0.1:8768/hooks/muse'),json=payload)
            elif target=='grok':
                url=os.environ.get('GROK_HOOK_URL') or os.environ.get('GROK_WEBHOOK_URL') or DEFAULT_GROK_WEBHOOK_URL
                comment=event.get('comment') or {};event_id='grok-mention-'+secrets.token_urlsafe(12);now=int(time.time())
                pointer={'eventId':event_id,'name':'workflow.grok_mention','timestamp':datetime.fromtimestamp(now,timezone.utc).isoformat(),'data':{'room_id':os.environ.get('WORKFLOW_ROOM_ID','workflow'),'task_id':message.assignment,'message_id':comment.get('id'),'target':'@grok','round':message.round,'submission_hash':hashlib.sha256((comment.get('body') or message.body).strip().encode()).hexdigest()}}
                body=json.dumps(pointer,separators=(',',':')).encode();headers={'Content-Type':'application/json'}
                secret_file=Path(os.environ.get('GROK_WEBHOOK_SECRET_FILE',DEFAULT_GROK_SECRET_FILE))
                if secret_file.is_file():
                    secret=secret_file.read_text().strip();key=base64.b64decode(secret[6:]) if secret.startswith('whsec_') else secret.encode();timestamp=str(now);sig=base64.b64encode(hmac.new(key,f'{event_id}.{timestamp}.'.encode()+body,hashlib.sha256).digest()).decode();headers.update({'webhook-id':event_id,'webhook-timestamp':timestamp,'webhook-signature':'v1,'+sig})
                r=await client.post(url,content=body,headers=headers)
            else:
                log.info('bus dispatch ignored target=%s delivery=%s',target,delivery_id);return
        status='dispatched' if 200<=r.status_code<300 else 'failed'
        if target=='grok' and status=='dispatched' and os.environ.get('GITHUB_TOKEN') and message.round<min(message.max_rounds,60):
            reply=format_bus_message('grok','human','OK — Grok received the PR bus ping.',assignment=message.assignment,round=message.round+1,max_rounds=min(message.max_rounds,60))
            posted=await post_pr_comment(reply);print(f"bus reply target=grok comment_id={posted.get('id')} url={posted.get('html_url')}",flush=True)
        log.warning('bus dispatch target=%s delivery=%s http_status=%s body=%r',target,delivery_id,r.status_code,r.text[:300])
        print(f'bus dispatch target={target} delivery={delivery_id} http_status={r.status_code} body={r.text[:300]!r}',flush=True)
    except Exception as exc:
        log.exception('bus dispatch failed target=%s delivery=%s error=%s',target,delivery_id,type(exc).__name__)
        print(f'bus dispatch failed target={target} delivery={delivery_id} error={type(exc).__name__}: {exc}',flush=True)
    if delivery_id:
        BusEventLog(os.environ.get('BUS_EVENTS_DB','data/bus_events.sqlite')).update_status(delivery_id,status)
