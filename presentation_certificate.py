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
        raise ValueError('input too large')
    target_id=payload.get('target_id'); alternatives=payload.get('alternatives')
    if not isinstance(target_id,str) or not _ID.match(target_id): raise ValueError('invalid target_id')
    if not isinstance(alternatives,list) or not (1<=len(alternatives)<=MAX_ALTERNATIVES):
        raise ValueError('alternatives must be 1..64')
    seen=set(); target=None; all_q=set()
    for alt in alternatives:
        if not isinstance(alt,dict): raise ValueError('alternative must be object')
        aid=alt.get('id'); cls=alt.get('class'); quals=alt.get('qualifiers')
        if not isinstance(aid,str) or not _ID.match(aid): raise ValueError('invalid alternative id')
        if aid in seen: raise ValueError('duplicate alternative id')
        seen.add(aid)
        if not isinstance(cls,str) or not cls or len(cls.encode('utf-8'))>256: raise ValueError('invalid class')
        if not isinstance(quals,dict): raise ValueError('qualifiers must be object')
        for q,v in quals.items():
            if not isinstance(q,str) or not _QID.match(q): raise ValueError('invalid qualifier id')
            all_q.add(q)
            if v is not None and (not isinstance(v,str) or len(v.encode('utf-8'))>MAX_VALUE_BYTES):
                raise ValueError('invalid qualifier value')
        if aid==target_id: target=alt
    if target is None: raise ValueError('target not found')
    if len(all_q)>MAX_QUALIFIERS: raise ValueError('too many qualifiers')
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
