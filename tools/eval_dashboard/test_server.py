import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from server import Observer, safe_id, summarize_window


class ObserverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.window = self.root / 'dev-mar'
        self.window.mkdir()
        self.put(self.root / 'progress.json', {'status':'running', 'selected_windows':['dev-mar']})
        self.put(self.root / 'run.json', {'configuration':{'model':{'model':'test-model'},'max_llm_concurrency':20}})
        self.put(self.window / 'input.json', {'events':[{'changed_paths':['a.py']}]})

    def put(self, path, value):
        path.write_text(json.dumps(value))

    def test_missing_window_is_unknown_not_zero_denominator(self):
        result = summarize_window(self.root / 'missing', 'missing')
        self.assertEqual(result['state'], 'not_started')
        self.assertIsNone(result['chunks_planned'])

    def test_deduplicates_final_submissions_and_never_exports_raw_payloads(self):
        event = {'category':'llm','name':'chunk_review','status':'success','timestamp':'2026-01-01T00:00:00Z',
                 'metadata':{'review_complete':True,'provider_http':{'task_id':'pr-1:a:hunk-1','response_headers':{'secret':'DO-NOT-EXPORT'}}}}
        self.put(self.window / 'model-trace.json', {'aggregate':{'input_tokens':100},'events':[event,event]})
        data = summarize_window(self.window, 'dev-mar')
        self.assertEqual(data['chunks_returned'], 1)
        self.assertEqual(data['input_tokens'], 100)
        self.assertNotIn('DO-NOT-EXPORT', json.dumps(data))

    def test_saved_responses_and_complete_integrations_are_separate(self):
        self.put(self.window / 'event-0001.json', {'status':'running','execution_completed':False,
            'coverage':{'chunk_plan':[{'chunk_id':'c1'},{'chunk_id':'c2'}]},
            'calls':[{'status':'success','response':{'chunk_id':'c1'}},{'status':'success','response':{'chunk_id':'c1'}}]})
        data = summarize_window(self.window, 'dev-mar')
        self.assertEqual(data['chunks_planned'], 2)
        self.assertEqual(data['chunks_saved'], 1)
        self.assertEqual(data['integrations_saved'], 0)

    def test_tool_errors_and_budget_stops_are_deduplicated(self):
        tool = {'category':'tool','metadata':{'session':'s','round':1,'task_id':'c','request':{'call_id':'t'},'response':{'status':'error','error':{'code':'invalid_arguments'}}}}
        stop = {'category':'retrieval_control','metadata':{'task_id':'c','stop_reason':'retrieval_round_budget'}}
        self.put(self.window / 'model-trace.json', {'events':[tool,tool,stop,stop]})
        data = summarize_window(self.window, 'dev-mar')
        self.assertEqual(data['tool_calls'], 1)
        self.assertEqual(data['tool_errors'], 1)
        self.assertEqual(data['budget_stops'], 1)

    def test_cache_avoids_repeated_reads(self):
        observer = Observer(self.root)
        first = observer.snapshot()
        with patch('server.read_json', side_effect=AssertionError('must use cache')):
            self.assertIs(observer.snapshot(), first)

    def test_read_failure_keeps_previous_snapshot(self):
        observer = Observer(self.root)
        observer.snapshot()
        observer.last_refresh = 0
        with patch('server.read_json', side_effect=ValueError('partial read')):
            result = observer.snapshot()
        self.assertTrue(result['stale'])
        self.assertEqual(result['windows'][0]['id'], 'dev-mar')

    def test_disallows_window_traversal(self):
        self.assertFalse(safe_id('../secrets'))
        self.put(self.root / 'progress.json', {'status':'running','selected_windows':['../secrets']})
        with self.assertRaises(ValueError):
            Observer(self.root).snapshot()


if __name__ == '__main__':
    unittest.main()
