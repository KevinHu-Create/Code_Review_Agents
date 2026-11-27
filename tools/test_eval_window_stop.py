import json
from pathlib import Path
import tempfile
import unittest

from eval_window_stop import classify


class WindowStopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run = Path(self.tmp.name)
        self.policy = {'run_id':self.run.name, 'state':'armed', 'fence_path':'dev-mar-apr',
                       'stop_after':'dev-jun','required_completed_windows':['dev-mar','dev-apr','dev-may','dev-jun'],
                       'skipped_windows':['dev-mar-apr','dev-may-jun','dev-mar-jun'], 'reason':'user request'}
        self.put('stop-after.json', self.policy)
        self.put('dev-mar-apr', {'kind':'user_requested_window_boundary_fence','run_id':self.run.name})
        self.put('progress.json', {'status':'running','windows':[]})
        (self.run / '.run.lock').touch()

    def put(self, name, value):
        path = self.run / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    def test_running_month_is_not_changed(self):
        before = (self.run/'progress.json').read_bytes()
        self.assertEqual(classify(self.run), 'waiting')
        self.assertEqual((self.run/'progress.json').read_bytes(), before)

    def test_unrelated_error_is_not_relabelled(self):
        self.put('progress.json', {'status':'stopped_on_error','error_type':'RuntimeError','windows':[]})
        self.assertEqual(classify(self.run), 'stopped_before_expected_boundary')

    def test_incomplete_months_are_not_claimed_complete(self):
        self.put('progress.json', {'status':'stopped_on_error','error_type':'NotADirectoryError','windows':[]})
        self.assertEqual(classify(self.run), 'stopped_before_expected_boundary')

    def test_expected_exit_classified_without_touching_results(self):
        self.put('progress.json', {'status':'stopped_on_error','error_type':'NotADirectoryError',
            'windows':[{'window_id':w,'status':'complete'} for w in self.policy['required_completed_windows']]})
        result = {'status':'complete','execution_completed':True}
        self.put('dev-jun/result.json', result)
        self.put('dev-jun/execution.json', result)
        before = (self.run/'dev-jun/result.json').read_bytes()
        self.assertEqual(classify(self.run), 'completed')
        self.assertEqual((self.run/'dev-jun/result.json').read_bytes(), before)
        p = json.loads((self.run/'progress.json').read_text())
        self.assertEqual(p['status'], 'stopped_by_user')
        self.assertEqual(p['boundary_exit']['error_type'], 'NotADirectoryError')
        self.assertEqual(classify(self.run), 'completed')


if __name__ == '__main__':
    unittest.main()
