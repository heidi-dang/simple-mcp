"""Presentation ambiguity certificate.

Differentiated MCP contract; algorithm prior art: rough-set reducts,
unique column combinations, and referring-expression generation.
Pure deterministic function: no I/O, state, or execution.
"""
from __future__ import annotations
import itertools, json, re
from typing import Any

_ID=re.compile(r'^[A-Za-z0-9_-]{1,64}$')
_QID=re.compile(r'^[A-Za-z][A-Za-z0-9_-]{0,31}$')
MAX_ALTERNATIVES=64; MAX_QUALIFIERS=16; MAX_VALUE_BYTES=256; MAX_INPUT_BYTES=65536

def _presentation(target_q:dict, qids) -> str:
    return json.dumps([[q,target_q[q]] for q in sorted(qids)],ensure_ascii=False,separators=(',',':'))

def _cost(target_q:dict,qids)->int:
    return len(_presentation(target_q,qids).encode('utf-8'))

def presentation_ambiguity_certificate(payload:dict[str,Any])->dict[str,Any]:
    if not isinstance(payload,dict): raise ValueError('payload must be object')
    if len(json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode('utf-8'))>MAX_INPUT_BYTES:
        raise ValueError('input_limit: input too large')
    if set(payload)-{'target_id','alternatives'}: raise ValueError('unknown property')
    target_id=payload.get('target_id'); alternatives=payload.get('alternatives')
    if not isinstance(target_id,str) or not _ID.fullmatch(target_id): raise ValueError('invalid target_id')
    if not isinstance(alternatives,list) or not (1<=len(alternatives)<=MAX_ALTERNATIVES):
        raise ValueError('input_limit: alternatives must be 1..64')
    seen=set(); target=None; all_q=set()
    for alt in alternatives:
        if not isinstance(alt,dict): raise ValueError('alternative must be object')
        if set(alt)-{'id','class','qualifiers'}: raise ValueError('unknown alternative property')
        aid=alt.get('id'); cls=alt.get('class'); quals=alt.get('qualifiers')
        if not isinstance(aid,str) or not _ID.fullmatch(aid): raise ValueError('invalid alternative id')
        if aid in seen: raise ValueError('duplicate alternative id')
        seen.add(aid)
        if not isinstance(cls,str) or not cls or len(cls.encode('utf-8'))>256: raise ValueError('invalid class')
        if not isinstance(quals,dict): raise ValueError('qualifiers must be object')
        for q,v in quals.items():
            if not isinstance(q,str) or not _QID.fullmatch(q): raise ValueError('invalid qualifier id')
            all_q.add(q)
            if v is not None and (not isinstance(v,str) or len(v.encode('utf-8'))>MAX_VALUE_BYTES):
                raise ValueError('invalid qualifier value')
        if aid==target_id: target=alt
    if target is None: raise ValueError('target not found')
    if len(all_q)>MAX_QUALIFIERS: raise ValueError('input_limit: too many qualifiers')
    tq={q:v for q,v in target['qualifiers'].items() if v is not None}
    qids=sorted(tq)
    conflicting=[a for a in alternatives if a['class']!=target['class']]
    separators={}
    for alt in conflicting:
        seps={q for q in qids if alt['qualifiers'].get(q) is not None and alt['qualifiers'].get(q)!=tq[q]}
        separators[alt['id']]=seps
        if not seps:
            return {'status':'ambiguous','ambiguity_witness':alt['id'],'qualifiers':None,'presentation':None,
                    'scope':'supplied_alternatives_only'}
    best=None
    for r in range(len(qids)+1):
        for combo in itertools.combinations(qids,r):
            s=set(combo)
            if all(s & separators[a['id']] for a in conflicting):
                key=(_cost(tq,combo),len(combo),combo)
                if best is None or key<best[0]: best=(key,combo)
    combo=best[1]; presentation=_presentation(tq,combo); pbytes=len(presentation.encode('utf-8'))
    baseline=_cost(tq,qids)
    witnesses={}
    for q in combo:
        rest=set(combo)-{q}
        for alt in conflicting:
            if not (rest & separators[alt['id']]):
                witnesses[q]=alt['id']; break
    return {'status':'separated','qualifiers':list(combo),'presentation':presentation,
            'presentation_bytes':pbytes,'baseline_bytes':baseline,'saved_bytes':baseline-pbytes,
            'omission_witnesses':witnesses,'scope':'supplied_alternatives_only'}


INPUT_SCHEMA={"type":"object","additionalProperties":False,"required":["target_id","alternatives"],"properties":{"target_id":{"type":"string","pattern":"^[A-Za-z0-9_-]{1,64}$"},"alternatives":{"type":"array","minItems":1,"maxItems":64,"items":{"type":"object","additionalProperties":False,"required":["id","class","qualifiers"],"properties":{"id":{"type":"string","pattern":"^[A-Za-z0-9_-]{1,64}$"},"class":{"type":"string","minLength":1,"maxLength":256},"qualifiers":{"type":"object","maxProperties":16,"propertyNames":{"pattern":"^[A-Za-z][A-Za-z0-9_-]{0,31}$"},"additionalProperties":{"type":["string","null"],"maxLength":256}}}}}}}
_QID_SCHEMA={"type":"string","pattern":"^[A-Za-z][A-Za-z0-9_-]{0,31}$"}
_ID_SCHEMA={"type":"string","pattern":"^[A-Za-z0-9_-]{1,64}$"}
OUTPUT_SCHEMA={"oneOf":[
 {"type":"object","additionalProperties":False,"required":["status","qualifiers","presentation","presentation_bytes","baseline_bytes","saved_bytes","omission_witnesses","scope"],"properties":{"status":{"const":"separated"},"qualifiers":{"type":"array","items":_QID_SCHEMA},"presentation":{"type":"string"},"presentation_bytes":{"type":"integer","minimum":0},"baseline_bytes":{"type":"integer","minimum":0},"saved_bytes":{"type":"integer","minimum":0},"omission_witnesses":{"type":"object","propertyNames":_QID_SCHEMA,"additionalProperties":_ID_SCHEMA},"scope":{"const":"supplied_alternatives_only"}}},
 {"type":"object","additionalProperties":False,"required":["status","ambiguity_witness","qualifiers","presentation","scope"],"properties":{"status":{"const":"ambiguous"},"ambiguity_witness":_ID_SCHEMA,"qualifiers":{"type":"null"},"presentation":{"type":"null"},"scope":{"const":"supplied_alternatives_only"}}},
 {"type":"object","additionalProperties":False,"required":["code","error"],"properties":{"code":{"enum":["invalid_input","input_limit"]},"error":{"type":"string"}}}]}

def tool_result(payload):
    try:
        result=presentation_ambiguity_certificate(payload)
        return {"content":[{"type":"text","text":json.dumps(result,ensure_ascii=False,separators=(',',':'))}],
                "structuredContent":result,"isError":False}
    except ValueError as exc:
        msg=str(exc); code="input_limit" if msg.startswith("input_limit:") else "invalid_input"
        reason=msg.split(":",1)[1].strip() if code=="input_limit" else msg
        err={"code":code,"error":reason}
        return {"content":[{"type":"text","text":json.dumps(err,separators=(',',':'))}],
                "structuredContent":err,"isError":True}


class PresentationSchemaMiddleware:
    """Reject schema-invalid presentation tool calls before SDK argument stripping."""
    def __init__(self, app): self.app=app
    async def __call__(self, scope, receive, send):
        if scope.get('type')!='http' or scope.get('path')!='/mcp' or scope.get('method')!='POST':
            return await self.app(scope,receive,send)
        chunks=[];more=True
        while more:
            msg=await receive();chunks.append(msg.get('body',b''));more=msg.get('more_body',False)
        raw=b''.join(chunks)
        async def replay():
            return {'type':'http.request','body':raw,'more_body':False}
        try:
            payload=json.loads(raw)
            params=payload.get('params') or {}
            if payload.get('method')=='tools/call' and params.get('name')=='presentation_ambiguity_certificate':
                from jsonschema import Draft202012Validator
                errors=sorted(Draft202012Validator(INPUT_SCHEMA).iter_errors(params.get('arguments')),key=lambda e:list(e.path))
                if errors:
                    body=json.dumps({'jsonrpc':'2.0','id':payload.get('id'),'error':{'code':-32602,'message':'Invalid params: '+errors[0].message}}).encode()
                    await send({'type':'http.response.start','status':400,'headers':[(b'content-type',b'application/json'),(b'content-length',str(len(body)).encode())]})
                    await send({'type':'http.response.body','body':body})
                    return
        except Exception:
            pass
        return await self.app(scope,replay,send)
