"""Consecutive, independently recorded command checks."""
import unittest
import test_quality as tq

q = tq.q

class RequiredPasses(unittest.TestCase):
    def setUp(self):
        self.check = {'id': 'c', 'kind': 'command', 'mandatory': True,
                      'stage': 'task', 'criteria': ['AC1'], 'command': ['true'],
                      'required_passes': 2}
        self.record = {'check_id': 'c', 'kind': 'cli-run', 'result': 'pass',
                       'timed_out': False, 'exit_code': 0, 'argv': ['true'],
                       'criteria': ['AC1'], 'revision': 'head', 'policy_sha256': 'hash',
                       'sources': {}, 'run_id': 'one', 'command': 'true', 'environment': 'cli-run',
                       'attested': False, 'started_at': '2026-01-01T00:00:00+00:00',
                       'ended_at': '2026-01-01T00:00:01+00:00', 'timeout_seconds': 10,
                       'output_sha256': 'a' * 64, 'output_bytes': 0, 'output_tail': ''}

    def state(self, records):
        return q._command_evidence({'verifications': records}, self.check, 'head', 'hash', {})

    def test_validation(self):
        self.assertEqual([], q.validate_check(self.check))
        for value in (True, 0, 11, 1.5, '2'):
            self.assertTrue(q.validate_check(dict(self.check, required_passes=value)))
        self.assertTrue(q.validate_check(dict(self.check, stage='candidate')))

    def test_consecutive_unique_bound_passes(self):
        self.assertNotEqual('pass', self.state([self.record])[0])
        self.assertNotEqual('pass', self.state([self.record, self.record])[0])
        second = dict(self.record, run_id='two')
        self.assertEqual('pass', self.state([self.record, second])[0])
        self.assertEqual('missing', self.state([dict(self.record, result='fail'), second])[0])
        self.assertEqual('missing', self.state([dict(self.record, revision='old'), second])[0])
        self.assertNotEqual('pass', self.state([self.record, dict(second, output_sha256=None)])[0])
        for changes in ({'result': 'fail'}, {'timed_out': True}, {'revision': 'old'},
                        {'policy_sha256': 'old'}, {'sources': {'x': 'old'}},
                        {'criteria': []}, {'argv': ['false']}, {'exit_code': None}):
            self.assertNotEqual('pass', self.state([self.record, second, dict(second, run_id='three', **changes)])[0], changes)

    def test_stale_binding_is_not_a_repair_failure(self):
        for change in ({'revision': 'old'}, {'policy_sha256': 'old'}, {'sources': {'x': 'old'}}):
            self.assertEqual('stale', self.state([dict(self.record, **change)])[0], change)
        self.assertEqual('fail', self.state([dict(self.record, result='fail')])[0])

    def test_mapped_exit_and_invalid_id(self):
        self.check['result'] = {'exit_codes': {'3': 'pass'}}
        first = dict(self.record, exit_code=3, enforcer={'outcome': 'pass', 'exit_outcome': 'pass'})
        second = dict(first, run_id='two')
        self.assertEqual('pass', self.state([first, second])[0])
        self.assertNotEqual('pass', self.state([first, dict(second, run_id=[])])[0])

    def test_ci_reruns_and_policy_weakening(self):
        rows = q.rerun_commands('.', [self.check])
        self.assertEqual(2, len(rows))
        self.assertEqual(2, len({r['run_id'] for r in rows}))
        self.assertTrue(all(r['result'] == 'pass' for r in rows))
        self.assertTrue(q.weakening_blockers({'checks': [self.check]},
                         {'checks': [dict(self.check, required_passes=1)]}))

class RealCli(tq.TempRepo):
    def test_two_cli_runs_are_required(self):
        import os
        import json
        pol = {'version': 1, 'checks': [{'id': 'c', 'kind': 'command',
               'mandatory': True, 'stage': 'task', 'criteria': ['AC1'],
               'command': ['true'], 'required_passes': 2}]}
        self.write_policy_file(pol)
        head = self.commit_all('policy')
        task = tq.task('T1', status='in_progress', worktree=self.repo,
                       base_sha=head, tip_sha=head, acceptance_criteria=['AC1'])
        plan = tq.write_plan(self.dir, tq.graph(task))
        args = ('--plan', plan, '--repo', self.repo, 'run-verification', 'T1',
                '--criteria', 'AC1', '--lock-dir', os.path.join(self.dir, 'lock'), '--check-id', 'c')
        code, out = tq.run_cli(*args)
        self.assertEqual(0, code, out)
        _, graph = tq.jc.load_plan(plan)
        result = q.evaluate_checks(graph, pol, tq.resolved_ok(pol), graph['tasks'][0], revision=head, repo=self.repo)
        self.assertIn('1 of 2', result['blockers'][0]['reason'])
        gate_args = ('--plan', plan, '--repo', self.repo, 'quality', 'gate', '--task', 'T1', '--json')
        code, out = tq.run_cli(*gate_args)
        self.assertEqual(1, code, out)
        self.assertIn('1 of 2', out)
        code, out = tq.run_cli(*args)
        self.assertEqual(0, code, out)
        _, graph = tq.jc.load_plan(plan)
        result = q.evaluate_checks(graph, pol, tq.resolved_ok(pol), graph['tasks'][0], revision=head, repo=self.repo)
        self.assertEqual([], result['blockers'])
        code, out = tq.run_cli(*gate_args)
        self.assertEqual(0, code, out)
        records = graph['tasks'][0]['verifications']
        self.assertNotEqual(records[0]['run_id'], records[1]['run_id'])

class RealCi(tq.CiBase):
    def test_ci_requires_both_receipts(self):
        import json
        from unittest.mock import patch
        check = {'id': 'c', 'kind': 'command', 'mandatory': True, 'stage': 'task',
                 'criteria': ['AC1'], 'command': ['true'], 'required_passes': 2}
        self.pol = {'version': 1, 'checks': [check]}
        self.write_policy_file(self.pol)
        self.base = self.commit_all('multi-pass policy')
        self.change('src/ok.py')
        code, out = self.gate('--rerun-only', evidence=False)
        self.assertEqual(0, code, out)
        self.assertEqual(2, len(json.loads(out)['rerun']))
        one = [{'check': 'c', 'result': 'pass', 'exit_code': 0,
                'timed_out': False, 'run_id': 'same'}]
        for rows in (one, one + one):
            with patch.object(q, 'rerun_commands', return_value=rows):
                code, out = self.gate('--rerun-only', evidence=False)
            self.assertEqual(1, code, out)
            self.assertIn('independent reruns', out)
