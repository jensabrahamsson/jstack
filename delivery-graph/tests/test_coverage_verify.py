import hashlib
import json
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / 'makeitso'


class CoverageTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.plan = {'version': 1, 'requirements': [{'id': 'R1', 'suite': 's1', 'tests': ['test 1']}, {'id': 'R2', 'suite': 's1', 'tests': ['test 1']}], 'open': []}
        self.artifact = self.root / 'artifact.zip'
        with zipfile.ZipFile(self.artifact, 'w') as archive:
            archive.writestr('file', 'content')
        self.evidence = self.root / 'evidence'
        (self.evidence / 's1').mkdir(parents=True)
        self.result = {'sha256': hashlib.sha256(self.artifact.read_bytes()).hexdigest(), 'checks': [{'name': 'test 1', 'pass': True}], 'result': 'PASS'}

    def run_gate(self):
        (self.root / 'plan.json').write_text(json.dumps(self.plan))
        (self.evidence / 's1' / 'results.json').write_text(json.dumps(self.result))
        out = self.root / 'out.json'
        out.unlink(missing_ok=True)
        proc = subprocess.run([str(CLI), 'verify-coverage', '--plan', str(self.root / 'plan.json'), '--artifact', str(self.artifact), '--evidence', str(self.evidence), '--out', str(out)], capture_output=True, text=True)
        return proc.returncode, json.loads(out.read_text())

    def test_pass_and_shared_test(self):
        code, report = self.run_gate()
        self.assertEqual(code, 0)
        self.assertEqual([x['result'] for x in report['requirements']], ['PASS', 'PASS'])
        self.assertEqual(len(report['evidence_sha256']['s1']), 64)

    def test_fail_closed(self):
        cases = [lambda: self.result.update(sha256='stale'), lambda: self.result['checks'][0].update({'pass': False}), lambda: self.result.update(checks=[]), lambda: self.result['checks'].append({'name': 'extra', 'pass': True}), lambda: self.plan.update(open=['Q11']), lambda: self.plan['requirements'].append(dict(self.plan['requirements'][0])), lambda: self.plan['requirements'][0].update(suite='../bad')]
        for mutate in cases:
            with self.subTest(mutate=mutate):
                original_plan = json.loads(json.dumps(self.plan))
                original_result = json.loads(json.dumps(self.result))
                mutate()
                code, report = self.run_gate()
                self.assertNotEqual(code, 0)
                self.assertEqual(report['result'], 'FAIL')
                self.plan, self.result = original_plan, original_result

    def test_mixed_failure_and_open(self):
        self.plan['requirements'][0]['tests'].append('test 2')
        self.result['checks'].append({'name': 'test 2', 'pass': False})
        self.result['result'] = 'FAIL'
        code, report = self.run_gate()
        self.assertNotEqual(code, 0)
        self.assertEqual([x['status'] for x in report['requirements'][0]['checks']], ['pass', 'failed'])
        self.result['checks'][1]['pass'] = True
        self.result['result'] = 'PASS'
        self.plan['open'] = ['Q11']
        code, report = self.run_gate()
        self.assertNotEqual(code, 0)
        self.assertEqual(report['executable_result'], 'PASS')
        self.assertEqual(report['open'], ['Q11'])
        self.plan['open'] = ['R1']
        self.assertNotEqual(self.run_gate()[0], 0)

    def test_skip_rejected(self):
        self.result['checks'][0]['skipped'] = True
        self.assertNotEqual(self.run_gate()[0], 0)

    def test_unaccounted_evidence_and_existing_output(self):
        (self.evidence / 'extra').mkdir()
        code, report = self.run_gate()
        self.assertNotEqual(code, 0)
        self.assertIn('unaccounted evidence', report['errors'][0])
        out = self.root / 'out.json'
        before = out.read_bytes()
        proc = subprocess.run([str(CLI), 'verify-coverage', '--plan', str(self.root / 'plan.json'), '--artifact', str(self.artifact), '--evidence', str(self.evidence), '--out', str(out)], capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(out.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
