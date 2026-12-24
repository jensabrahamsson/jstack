import json
import os
import subprocess
import unittest
from pathlib import Path

import test_quality as tq
import jstack_cli as cli

BIN = str(Path(__file__).resolve().parents[1] / 'makeitso')


class DesignReadiness(tq.TempRepo):
    def run_command(self, *args):
        return subprocess.run([BIN, '--plan', self.plan, '--repo', self.repo, *args],
                              cwd=self.repo, text=True, capture_output=True)

    def setUp(self):
        super().setUp()
        g = tq.graph(tq.task('TV'), tq.task('T1', status='done', blocked_by=['TV']),
                     tq.task('T2', status='blocked', blocked_by=['T1']),
                     verification_design={'task': 'TV', 'consumers': ['T1', 'T2']})
        self.plan = tq.write_plan(self.repo, g)

    def test_cli_transition_schedule_and_advance(self):
        ready = self.run_command('ready')
        self.assertEqual(0, ready.returncode, ready.stdout + ready.stderr)
        self.assertIn('TV', ready.stdout)
        self.assertNotIn('T2', ready.stdout)
        before = Path(self.plan).read_text()
        result = self.run_command('transition', 'T2', 'ready')
        self.assertNotEqual(0, result.returncode, result.stdout)
        self.assertEqual(before, Path(self.plan).read_text())
        result = self.run_command('quality', 'next', '--json')
        data = json.loads(result.stdout)
        actions = next(e['actions'] for e in data['tasks'] if e['task'] == 'T2')
        self.assertFalse(any(a['kind'] in ('transition', 'start') for a in actions))
        self.run_command('quality', 'advance')
        _, g = cli.load_plan(self.plan)
        self.assertEqual('blocked', g['tasks'][2]['status'])
        g['tasks'][0]['status'] = 'integrated'
        tq.write_plan(self.repo, g)
        result = self.run_command('transition', 'T2', 'ready')
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        _, g = cli.load_plan(self.plan)
        self.assertEqual('ready', g['tasks'][2]['status'])

    def test_malformed_questions_do_not_raise(self):
        _, g = cli.load_plan(self.plan)
        g['questions'] = [{'id': ['bad']}]
        self.assertTrue(cli.validate(g))
        self.assertTrue(cli.verification_design_errors(g))

    def test_design_status_agrees_across_cli_paths(self):
        for status in cli.STATUSES:
            with self.subTest(status=status):
                _, g = cli.load_plan(self.plan)
                g['tasks'][0]['status'] = status
                g['tasks'][2]['status'] = 'blocked'
                tq.write_plan(self.repo, g)
                accepted = status in ('integrated', 'verified', 'done')
                ready = self.run_command('ready')
                self.assertEqual(0, ready.returncode, ready.stdout + ready.stderr)
                self.assertEqual(accepted, 'T2' in ready.stdout)
                result = self.run_command('quality', 'next', '--json')
                data = json.loads(result.stdout)
                actions = next(e['actions'] for e in data['tasks'] if e['task'] == 'T2')
                self.assertEqual(accepted, any(a['kind'] == 'transition' for a in actions))
                result = self.run_command('transition', 'T2', 'ready')
                self.assertEqual(accepted, result.returncode == 0, result.stdout + result.stderr)
                _, g = cli.load_plan(self.plan)
                g['tasks'][2]['status'] = 'ready'
                tq.write_plan(self.repo, g)
                result = self.run_command('quality', 'next', '--json')
                data = json.loads(result.stdout)
                actions = next(e['actions'] for e in data['tasks'] if e['task'] == 'T2')
                self.assertEqual(accepted, any(a['kind'] == 'start' for a in actions))
                result = self.run_command('transition', 'T2', 'in_progress')
                self.assertEqual(accepted, result.returncode == 0, result.stdout + result.stderr)

    def test_schedule_and_advance_after_integration(self):
        _, g = cli.load_plan(self.plan)
        g['tasks'][0]['status'] = 'integrated'
        tq.write_plan(self.repo, g)
        result = self.run_command('quality', 'next', '--json')
        data = json.loads(result.stdout)
        actions = next(e['actions'] for e in data['tasks'] if e['task'] == 'T2')
        self.assertIn('transition', [a['kind'] for a in actions])
        result = self.run_command('quality', 'advance')
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        _, g = cli.load_plan(self.plan)
        self.assertEqual('ready', g['tasks'][2]['status'])

    def test_legacy_transition(self):
        _, g = cli.load_plan(self.plan)
        del g['verification_design']
        tq.write_plan(self.repo, g)
        result = self.run_command('transition', 'T2', 'ready')
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
