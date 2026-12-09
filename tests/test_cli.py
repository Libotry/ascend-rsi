import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from ascend_rsi import cli

ROOT = Path(__file__).resolve().parents[1]


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = self.root / 'input'; self.src.mkdir()
        self.csv = self.src / 'kernel_details.csv'
        self.csv.write_text('Name,Start Time(ns),Duration(ns),kind,rank_id,stream_id\nMatMul,1000,1000,compute,0,0\nMatMul,1400,1000,compute,0,1\nCast,2800,200,compute,0,0\n',encoding='utf-8')
        self.out = self.root / 'results'
        self.req = self.root / 'request.json'
        self.value = {'input_roots':[str(self.src)],'output_root':str(self.out),'goal':'overview','window_selection':{'kind':'full_range','confirmation':'explicit'}}
        self.req.write_text(json.dumps(self.value),encoding='utf-8')
    def tearDown(self): self.tmp.cleanup()
    def call(self,*args):
        return subprocess.run([sys.executable,str(ROOT/'shared/scripts/analyze.py'),*map(str,args)],capture_output=True,text=True,encoding='utf-8')
    def test_doctor(self):
        r=self.call('doctor'); self.assertEqual(r.returncode,0,r.stderr)
        self.assertEqual(json.loads(r.stdout)['mode'],'cpu_offline')
    def test_facts_pipeline_and_immutable_input(self):
        before=hashlib.sha256(self.csv.read_bytes()).hexdigest()
        r=self.call('analyze','--request',self.req,'--facts-only')
        self.assertEqual(r.returncode,0,r.stderr)
        result=json.loads((self.out/'result.json').read_text())
        self.assertEqual(result['execution_status'],'completed')
        self.assertEqual(result['topics']['schedule']['topic_status'],'not_requested')
        self.assertEqual(before,hashlib.sha256(self.csv.read_bytes()).hexdigest())
        self.assertEqual(result['artifacts']['report.md'],hashlib.sha256((self.out/'report.md').read_bytes()).hexdigest())
    def test_needs_window_then_resume(self):
        self.value.pop('window_selection'); self.req.write_text(json.dumps(self.value))
        r=self.call('prepare','--request',self.req); self.assertEqual(r.returncode,3,r.stderr)
        self.assertFalse((self.out/'result.json').exists())
        r=self.call('prepare','--request',self.req,'--resume','--full-range'); self.assertEqual(r.returncode,0,r.stderr)
    def test_no_silent_window_change(self):
        r=self.call('prepare','--request',self.req); self.assertEqual(r.returncode,0,r.stderr)
        self.value['window_selection']={'kind':'time_range','start_ns':'0','end_ns':'5000'}
        self.req.write_text(json.dumps(self.value))
        r=self.call('prepare','--request',self.req,'--resume')
        self.assertNotEqual(r.returncode,0); self.assertIn('CONTEXT_MISMATCH',r.stderr)
    def test_output_inside_input_rejected(self):
        self.value['output_root']=str(self.src/'output'); self.req.write_text(json.dumps(self.value))
        r=self.call('analyze','--request',self.req,'--facts-only'); self.assertNotEqual(r.returncode,0)
        self.assertIn('PATH_ESCAPE',r.stderr)
    def test_source_change_rejected(self):
        r=self.call('prepare','--request',self.req); self.assertEqual(r.returncode,0,r.stderr)
        self.csv.write_text(self.csv.read_text()+'Cast,4000,50,compute,0,0\n')
        r=self.call('topic','--run-dir',self.out,'--name','compute')
        self.assertNotEqual(r.returncode,0); self.assertIn('SOURCE_CHANGED',r.stderr)
    def test_dangling_findings_rejected(self):
        r=self.call('prepare','--request',self.req); self.assertEqual(r.returncode,0,r.stderr)
        context=json.loads((self.out/'context.json').read_text())
        value={'topic':'compute','context_hash':context['context_hash'],'topic_status':'completed',
               'checks':[{'check_id':'compute.offline_evidence','required':True,'status':'completed'}],
               'findings':[{'kind':'fact','claim_code':'OBSERVED_METRIC','verification_state':'observed','observation_refs':['fake'],'scope':{}}]}
        topic=self.root/'topic.json'; topic.write_text(json.dumps(value))
        r=self.call('validate-topic','--run-dir',self.out,'--result',topic)
        self.assertNotEqual(r.returncode,0); self.assertIn('DANGLING_EVIDENCE',r.stderr)
    def test_topic_check_status_mismatch_rejected_even_without_findings(self):
        r=self.call('prepare','--request',self.req); self.assertEqual(r.returncode,0,r.stderr)
        context=json.loads((self.out/'context.json').read_text())
        value={'topic':'compute','context_hash':context['context_hash'],'topic_status':'completed',
               'checks':[{'check_id':'compute.offline_evidence','required':True,'status':'limited'}],'findings':[]}
        topic=self.root/'topic.json'; topic.write_text(json.dumps(value))
        r=self.call('validate-topic','--run-dir',self.out,'--result',topic)
        self.assertNotEqual(r.returncode,0); self.assertIn('INVALID_TOPIC',r.stderr)
    def test_non_integer_time_range_rejected(self):
        for bad in ({'kind':'time_range','start_ns':1.9,'end_ns':3.9},
                    {'kind':'time_range','start_ns':False,'end_ns':True},
                    {'kind':'time_range','start_ns':'1.5','end_ns':'5'},
                    {'kind':'time_range','start_ns':0,'end_ns':1<<64}):
            self.value['window_selection']=bad
            self.req.write_text(json.dumps(self.value))
            r=self.call('prepare','--request',self.req)
            self.assertEqual(r.returncode,2,r.stderr); self.assertIn('INVALID_WINDOW',r.stderr)
    def test_partial_missing_step_rejected(self):
        self.csv.write_text('Name,Start Time(ns),Duration(ns),kind,rank_id,stream_id,step\nMatMul,1000,1000,compute,0,0,1\n',encoding='utf-8')
        self.value['window_selection']={'kind':'steps','steps':['1','999']}
        self.req.write_text(json.dumps(self.value))
        r=self.call('prepare','--request',self.req)
        self.assertNotEqual(r.returncode,0); self.assertIn('STEP_NOT_FOUND',r.stderr)
    def test_analyze_resume_preserves_committed_topic_receipt(self):
        r=self.call('prepare','--request',self.req); self.assertEqual(r.returncode,0,r.stderr)
        context=json.loads((self.out/'context.json').read_text())
        custom={'schema_version':'va-profile-topic-result/1.0','topic':'overview','context_hash':context['context_hash'],
                'topic_status':'limited','checks':[{'check_id':'overview.offline_evidence','required':True,'status':'limited'}],
                'reason_codes':['MANUAL_MARKER'],'findings':[],'observations':[]}
        topic=self.root/'overview.json'; topic.write_text(json.dumps(custom))
        r=self.call('validate-topic','--run-dir',self.out,'--result',topic); self.assertEqual(r.returncode,0,r.stderr)
        r=self.call('finalize','--run-dir',self.out); self.assertEqual(r.returncode,0,r.stderr)
        before=(self.out/'topics'/'overview.json').read_text(encoding='utf-8')
        r=self.call('analyze','--request',self.req,'--facts-only','--resume'); self.assertEqual(r.returncode,0,r.stderr)
        self.assertEqual(before,(self.out/'topics'/'overview.json').read_text(encoding='utf-8'))
    def test_empty_time_window_is_unusable(self):
        self.value['window_selection']={'kind':'time_range','start_ns':'90000','end_ns':'99000'}
        self.req.write_text(json.dumps(self.value))
        r=self.call('analyze','--request',self.req,'--facts-only')
        self.assertEqual(r.returncode,2,r.stderr)
        result=json.loads((self.out/'result.json').read_text())
        self.assertEqual(result['analysis_quality'],'unusable')
        self.assertEqual(result['topics']['overview']['topic_status'],'insufficient_data')
    def test_unitless_csv_is_unusable(self):
        self.csv.write_text('Name,Start Time,Duration\nMatMul,1000,500\n',encoding='utf-8')
        self.value.pop('window_selection'); self.req.write_text(json.dumps(self.value))
        r=self.call('analyze','--request',self.req,'--facts-only')
        self.assertEqual(r.returncode,2,r.stderr)
        result=json.loads((self.out/'result.json').read_text())
        self.assertEqual(result['analysis_quality'],'unusable')
        self.assertEqual(result['topics']['overview']['topic_status'],'insufficient_data')
    def test_remote_privacy_requires_authorization(self):
        self.value['privacy']={'mode':'external_llm_authorized'}; self.req.write_text(json.dumps(self.value))
        r=self.call('prepare','--request',self.req); self.assertEqual(r.returncode,2)
        self.assertFalse(self.out.exists())
    def test_expected_missing_rank_is_limited(self):
        self.value['expected_ranks']=['unknown:0','unknown:1']; self.req.write_text(json.dumps(self.value))
        r=self.call('analyze','--request',self.req,'--facts-only'); self.assertEqual(r.returncode,0,r.stderr)
        self.assertEqual(json.loads((self.out/'result.json').read_text())['analysis_quality'],'limited')
    def test_report_modified_is_not_idempotent_success(self):
        r=self.call('analyze','--request',self.req,'--facts-only'); self.assertEqual(r.returncode,0,r.stderr)
        payload=json.loads(r.stdout)
        self.assertTrue((self.out/'summary.md').exists())
        self.assertEqual(payload['summary_path'],str(self.out/'summary.md'))
        res=json.loads((self.out/'result.json').read_text(encoding='utf-8'))
        self.assertEqual(res['artifacts']['summary.md'],hashlib.sha256((self.out/'summary.md').read_bytes()).hexdigest())
        (self.out/'report.md').write_text('changed')
        r=self.call('finalize','--run-dir',self.out); self.assertNotEqual(r.returncode,0)
        self.assertIn('ARTIFACT_CHANGED',r.stderr)
    def test_summary_modified_is_not_idempotent_success(self):
        r=self.call('analyze','--request',self.req,'--facts-only'); self.assertEqual(r.returncode,0,r.stderr)
        (self.out/'summary.md').write_text('tampered',encoding='utf-8')
        r=self.call('finalize','--run-dir',self.out); self.assertNotEqual(r.returncode,0)
        self.assertIn('ARTIFACT_CHANGED',r.stderr)
    def test_safe_report_strings_and_large_time(self):
        self.assertNotIn('<script>',cli.clean_text('<script>![](http://x)'))
        self.assertEqual(cli.wire(1700000000000000001,'start_ns'),'1700000000000000001')

    def test_hash_sources_detects_same_size_mtime_tamper(self):
        r=self.call('prepare','--request',self.req,'--hash-sources')
        self.assertEqual(r.returncode,0,r.stderr)
        ctx=json.loads((self.out/'context.json').read_text(encoding='utf-8'))
        self.assertEqual(ctx.get('source_identity'),'sha256')
        self.assertTrue(all(s.get('sha256') for s in ctx['sources']))
        orig_bytes=self.csv.read_bytes()
        st=self.csv.stat()
        tampered=orig_bytes.replace(b'MatMul',b'DivAdd')
        self.assertEqual(len(tampered),len(orig_bytes))
        self.csv.write_bytes(tampered)
        os.utime(self.csv,ns=(st.st_atime_ns,st.st_mtime_ns))
        r2=self.call('finalize','--run-dir',self.out)
        self.assertNotEqual(r2.returncode,0)
        self.assertIn('SOURCE_CHANGED',r2.stderr)

if __name__=='__main__': unittest.main()
