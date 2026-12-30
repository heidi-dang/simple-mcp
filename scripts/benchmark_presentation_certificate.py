#!/usr/bin/env python3
"""Byte + real tokenizer benchmark. Requires: pip install tiktoken"""
import argparse,json,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from presentation_certificate import presentation_ambiguity_certificate as cert

def synthetic(n=64):
 alts=[]
 for i in range(n):
  q={f'q{j}':f'value-{j}-'+('x'*24) for j in range(15)}
  q['trial']='1' if i==0 else str(i+1)
  alts.append({'id':f'a{i}','class':'target' if i==0 else 'other','qualifiers':q})
 return {'target_id':'a0','alternatives':alts}

def main():
 ap=argparse.ArgumentParser();ap.add_argument('--encoding',default='o200k_base');args=ap.parse_args()
 try:
  import tiktoken
 except ImportError:
  print('tiktoken required: pip install tiktoken',file=sys.stderr);return 2
 enc=tiktoken.get_encoding(args.encoding)
 payload=synthetic();result=cert(payload)
 baseline=json.dumps([[q,payload['alternatives'][0]['qualifiers'][q]] for q in sorted(payload['alternatives'][0]['qualifiers'])],ensure_ascii=False,separators=(',',':'))
 candidate=result['presentation']
 # Full transcript scope: request payload + tool result, vs baseline presentation alone is also reported.
 request=json.dumps(payload,ensure_ascii=False,separators=(',',':'))
 cert_text=json.dumps(result,ensure_ascii=False,separators=(',',':'))
 rows=[]
 for name,text in [('baseline_presentation',baseline),('candidate_presentation',candidate),('request_payload',request),('certificate_result',cert_text),('full_candidate_transcript',request+cert_text)]:
  rows.append({'name':name,'utf8_bytes':len(text.encode()),'tokens':len(enc.encode(text)),'encoding':args.encoding})
 print(json.dumps({'rows':rows,'byte_saved':rows[0]['utf8_bytes']-rows[1]['utf8_bytes'],'token_saved':rows[0]['tokens']-rows[1]['tokens'],'result':result},indent=2,ensure_ascii=False))
 return 0
if __name__=='__main__':raise SystemExit(main())
