import unittest
from presentation_certificate import INPUT_SCHEMA, OUTPUT_SCHEMA, presentation_ambiguity_certificate as cert, tool_result

def alt(i,c,**q): return {'id':i,'class':c,'qualifiers':q}
class TestCert(unittest.TestCase):
    def test_trial_only(self):
        r=cert({'target_id':'t','alternatives':[alt('t','A',commit='abc',trial='1'),alt('x','B',commit='abc',trial='2')]})
        self.assertEqual(r['qualifiers'],['trial']);self.assertEqual(r['omission_witnesses'],{'trial':'x'})
    def test_two_short_beat_one_long(self):
        r=cert({'target_id':'t','alternatives':[alt('t','A',a='1',b='2',long='x'*100),
            alt('x','B',a='9',b='2',long='y'*100),alt('y','B',a='1',b='9',long='y'*100)]})
        self.assertEqual(r['qualifiers'],['a','b'])
    def test_ambiguous(self):
        r=cert({'target_id':'t','alternatives':[alt('t','A',trial='1'),alt('x','B',trial='1')]})
        self.assertEqual((r['status'],r['ambiguity_witness']),('ambiguous','x'))
    def test_missing_never_separates(self):
        r=cert({'target_id':'t','alternatives':[alt('t','A',trial=''),alt('x','B')]})
        self.assertEqual(r['status'],'ambiguous')
    def test_same_class_ignored(self):
        r=cert({'target_id':'t','alternatives':[alt('t','A',trial='1'),alt('x','A',trial='1')]})
        self.assertEqual((r['status'],r['qualifiers']),('separated',[]))
    def test_escaping_multibyte_bytes(self):
        r=cert({'target_id':'t','alternatives':[alt('t','A',trial='é"\\'),alt('x','B',trial='2')]})
        self.assertEqual(r['presentation_bytes'],len(r['presentation'].encode('utf-8')))
        self.assertIn('é',r['presentation'])
    def test_tie_lexicographic(self):
        r=cert({'target_id':'t','alternatives':[alt('t','A',b='1',a='1'),alt('x','B',b='2',a='2')]})
        self.assertEqual(r['qualifiers'],['a'])
    def test_bounds(self):
        with self.assertRaises(ValueError):
            cert({'target_id':'t','alternatives':[alt('t','A'),alt('t','B')]})
        with self.assertRaises(ValueError):
            cert({'target_id':'t','alternatives':[alt('t','A',**{f'q{i}':'1' for i in range(17)})]})
    def test_omission_witnesses(self):
        r=cert({'target_id':'t','alternatives':[alt('t','A',a='1',b='2'),
            alt('x','B',a='9',b='2'),alt('y','B',a='1',b='9')]})
        self.assertEqual(r['omission_witnesses'],{'a':'x','b':'y'})
    def test_baseline_saved(self):
        r=cert({'target_id':'t','alternatives':[alt('t','A',commit='abcdef',trial='1'),alt('x','B',commit='abcdef',trial='2')]})
        self.assertGreater(r['saved_bytes'],0);self.assertEqual(r['scope'],'supplied_alternatives_only')
    def test_terminal_newline_and_unknown(self):
        self.assertTrue(tool_result({'target_id':'t\n','alternatives':[alt('t','A')]})['isError'])
        self.assertEqual(tool_result({'target_id':'t','alternatives':[alt('t','A')],'x':1})['structuredContent']['code'],'invalid_input')
    def test_schemas_and_error_shape(self):
        self.assertFalse(INPUT_SCHEMA['additionalProperties']);self.assertEqual(len(OUTPUT_SCHEMA['oneOf']),3)
        r=tool_result({'target_id':'t','alternatives':[]})
        self.assertTrue(r['isError']);self.assertEqual(r['structuredContent']['code'],'input_limit')
if __name__=='__main__': unittest.main()
