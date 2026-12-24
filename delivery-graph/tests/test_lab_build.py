"""Local-only coordinator tests with a synthetic executable."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'lab_build.py'
FILES = ('REQUIREMENTS.md', 'Interface.md', 'Engineering.md', 'Brief.md')

class LabBuild(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.packet = self.root / 'packet'
        self.packet.mkdir()
        for name in FILES:
            (self.packet / name).write_text('Synthetic trusted input R1 AC1\n')
        self.binary = self.root / 'fake'
        self.out = self.root / 'out'

    def tearDown(self):
        self.tmp.cleanup()

    def fake(self, body):
        self.binary.write_text('#!' + sys.executable + '\n' + body + '\n')
        self.binary.chmod(0o700)

    def invoke(self):
        return subprocess.run([sys.executable, str(SCRIPT), '--packet', str(self.packet),
            '--out', str(self.out), '--binary', str(self.binary), '--allow-isolated-git'],
            text=True, capture_output=True)

    def test_synthetic_start_and_no_reuse(self):
        self.fake("import os; os.mkdir('candidate'); open('candidate/a','w').write('x'); print('{\"type\":\"thread.started\"}'); print('{\"type\":\"turn.started\"}'); print('{\"type\":\"turn.completed\"}')")
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('generated_unverified', result.stdout)
        self.assertNotEqual(self.invoke().returncode, 0)

    def test_rejects_out_of_scope_and_missing_candidate(self):
        self.fake("open('outside','w').write('x'); print('{\"type\":\"thread.started\"}'); print('{\"type\":\"turn.started\"}'); print('{\"type\":\"turn.completed\"}')")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse((self.out / 'evidence.json').exists())

    def test_rejects_linked_input(self):
        self.fake('pass')
        (self.packet / 'Brief.md').unlink()
        (self.packet / 'Brief.md').symlink_to(self.packet / 'Engineering.md')
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse(self.out.exists())

    def test_rejects_no_events(self):
        self.fake("import os; os.mkdir('candidate'); open('candidate/a','w').write('x')")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse((self.out / 'evidence.json').exists())

    def test_persistent_blocker_and_full_identifiers(self):
        (self.packet / 'REQUIREMENTS.md').write_text('R1 R2 R3 AC1 AC5 AC6')
        self.fake("import os; os.mkdir('candidate'); open('candidate/a','w').write('x'); print('{\"type\":\"thread.started\"}'); print('{\"type\":\"turn.started\"}'); print('{\"type\":\"turn.completed\"}')")
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = (self.out / 'PLAN.md').read_text()
        self.assertIn('"R3"', plan)
        self.assertIn('"AC6"', plan)
        self.assertIn('"blocked"', plan)
        self.assertIn('"T1"', plan)

    def test_failed_or_malformed_event_refused(self):
        self.fake("import os; os.mkdir('candidate'); open('candidate/a','w').write('x'); print('{\"type\":\"thread.started\"}'); print('{\"type\":\"turn.started\"}'); print('{\"type\":\"turn.failed\"}'); print('{\"type\":\"turn.completed\"}')")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertIn('verification', (self.out / 'failure.json').read_text())

    def test_rejects_candidate_hardlink(self):
        self.fake("import os; os.mkdir('candidate'); os.link('Brief.md','candidate/a'); print('{\"type\":\"thread.started\"}'); print('{\"type\":\"turn.started\"}'); print('{\"type\":\"turn.completed\"}')")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse((self.out / 'evidence.json').exists())

    def test_worker_failure_records_stage(self):
        self.fake('raise SystemExit(7)')
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('worker', (self.out / 'failure.json').read_text())
        self.assertFalse((self.out / 'evidence.json').exists())

    def test_dispatch_refusal_blocks_launch(self):
        import importlib.util
        import json
        from unittest.mock import patch
        spec = importlib.util.spec_from_file_location('lab_build_test', SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.fake("open('SHOULD_NOT_RUN', 'w').write('x')")
        real_run = module.run
        def refused(argv, cwd, env, timeout=120):
            result = real_run(argv, cwd, env, timeout)
            if 'dispatch' in argv:
                value = json.loads(result)
                value['tasks'][0]['start_ok'] = False
                value['tasks'][0]['start_refusals'] = ['synthetic refusal']
                return json.dumps(value).encode()
            return result
        args = ['lab_build.py', '--packet', str(self.packet), '--out', str(self.out),
                '--binary', str(self.binary), '--allow-isolated-git']
        with patch.object(module, 'run', side_effect=refused), patch.object(sys, 'argv', args):
            with self.assertRaises(ValueError):
                module.main()
        self.assertFalse((self.out / 'launch.json').exists())
        self.assertFalse((self.out / 'repo-wt').exists())
