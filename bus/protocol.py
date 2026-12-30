from __future__ import annotations
import json,os,re
from dataclasses import dataclass
DEFAULT_MAX_ROUNDS=int(os.environ.get('BUS_MAX_ROUNDS','60'))
_RE=re.compile(r'<!--\s*bus:\s*(\{.*?\})\s*-->',re.S)
@dataclass(frozen=True)
class BusMessage:
    sender:str; target:str; assignment:int|str|None=None; round:int=1; max_rounds:int=DEFAULT_MAX_ROUNDS; body:str=''
    @property
    def from_(self): return self.sender
    @property
    def to(self): return self.target
def parse_bus_message(text:str)->BusMessage|None:
    m=_RE.search(text or '')
    if not m:return None
    try:data=json.loads(m.group(1))
    except ValueError:return None
    sender=str(data.get('from','')).strip();target=str(data.get('to','')).strip()
    if not sender or not target:return None
    try:rnd=int(data.get('round',1));max_rounds=int(data.get('max_rounds',DEFAULT_MAX_ROUNDS))
    except (TypeError,ValueError):return None
    return BusMessage(sender,target,data.get('assignment'),rnd,max(1,max_rounds),_RE.sub('',text,count=1).strip())
def format_bus_message(sender:str,target:str,body:str,assignment=None,round:int=1,max_rounds:int=DEFAULT_MAX_ROUNDS)->str:
    meta={'from':sender,'to':target,'assignment':assignment,'round':round,'max_rounds':min(max_rounds,DEFAULT_MAX_ROUNDS)}
    return f"{body.strip()}\n<!-- bus: {json.dumps(meta,separators=(',',':'))} -->"
