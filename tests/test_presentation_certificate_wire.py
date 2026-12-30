import json,sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from jsonschema import Draft202012Validator
from presentation_certificate import INPUT_SCHEMA,OUTPUT_SCHEMA
from tests.test_mcp_protocol import IsolatedServer,envelope

ARGS={'target_id':'t','alternatives':[
 {'id':'t','class':'A','qualifiers':{'commit':'abc','trial':'1'}},
 {'id':'x','class':'B','qualifiers':{'commit':'abc','trial':'2'}}]}

class WireTests(unittest.TestCase):
 @classmethod
 def setUpClass(cls): cls.srv=IsolatedServer(authenticated=True)
 @classmethod
 def tearDownClass(cls): cls.srv.close()
 def post(self,payload,**kw):
  kw.setdefault('auth',{'Authorization':f'Bearer {self.srv.key}'})
  return self.srv.request(payload,**kw)
 def call(self,args=ARGS,**kw):
  return self.post(envelope('tools/call',name='presentation_ambiguity_certificate',arguments=args),**kw)
 def test_tools_list_schema(self):
  status,headers,body=self.post(envelope('tools/list'))
  self.assertEqual(status,200,body);self.assertNotIn('mcp-session-id',headers)
  tool=next(t for t in body['result']['tools'] if t['name']=='presentation_ambiguity_certificate')
  self.assertEqual(tool['inputSchema'],INPUT_SCHEMA)
  self.assertEqual(tool['outputSchema'],OUTPUT_SCHEMA)
  Draft202012Validator.check_schema(tool['inputSchema']);Draft202012Validator.check_schema(tool['outputSchema'])
 def test_call_success_wire(self):
  Draft202012Validator(INPUT_SCHEMA).validate(ARGS)
  status,headers,body=self.call()
  self.assertEqual(status,200,body);self.assertNotIn('mcp-session-id',headers)
  result=body['result'];self.assertEqual(result['resultType'],'complete');self.assertFalse(result['isError'])
  Draft202012Validator(OUTPUT_SCHEMA).validate(result['structuredContent'])
  self.assertEqual(result['structuredContent']['qualifiers'],['trial'])
  self.assertEqual(json.loads(result['content'][0]['text']),result['structuredContent'])
 def test_header_mismatches(self):
  for headers in ({'Mcp-Method':'tools/list'},{'Mcp-Name':'system_info'},{'Mcp-Method':None},{'Mcp-Name':None}):
   with self.subTest(headers=headers):
    status,_,body=self.call(headers=headers)
    self.assertEqual(status,400,body);self.assertEqual(body['error']['code'],-32020)
  status,_,body=self.call(version='2025-11-25')
  self.assertEqual(status,400,body);self.assertIn('error',body)
 def test_schema_and_tool_error_paths(self):
  for bad in (dict(ARGS,extra=True),{'target_id':'t','alternatives':[]}):
   status,_,body=self.call(bad)
   self.assertEqual(status,400,body);self.assertEqual(body['error']['code'],-32602)
  dup={'target_id':'t','alternatives':[ARGS['alternatives'][0],ARGS['alternatives'][0]]}
  status,_,body=self.call(dup)
  self.assertEqual(status,200,body);result=body['result'];self.assertTrue(result['isError'])
  Draft202012Validator(OUTPUT_SCHEMA).validate(result['structuredContent'])
  self.assertEqual(result['structuredContent']['code'],'invalid_input')
if __name__=='__main__':unittest.main()
