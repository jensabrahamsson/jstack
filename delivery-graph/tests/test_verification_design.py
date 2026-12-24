import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import unittest
import argparse
import contextlib
import io
from unittest.mock import patch

import jstack_cli as cli
from verification_design import validate_design

DIGEST = 'a' * 64
ROW = dict(id='R1', source='Requirement 1', entrypoint='parse input', valid='accepted value',
           change='change delimiter only', expected_valid='accepted', expected_invalid='rejected',
           observable='return value', test='check parser', layer='unit')


def graph():
    def task(id, deps):
        return dict(id=id, blocked_by=deps, status='ready', scope=[id],
                    traces_to=['R1'], acceptance_criteria=['works'])
    return dict(tasks=[task('TV', []), task('T1', ['TV']), task('T2', ['T1'])],
                verification_design=dict(task='TV', consumers=['T1', 'T2']))


class DesignTests(unittest.TestCase):
    def test_valid(self):
        validate_design(dict(version=1, inputs_sha256=DIGEST, rows=[ROW]), ['R1'], DIGEST)

    def test_invalid(self):
        plan = dict(version=1, inputs_sha256=DIGEST, rows=[ROW])
        bad = [dict(plan, version=True), dict(plan, inputs_sha256='B'*64),
               dict(plan, rows=[]), dict(plan, rows=[ROW, ROW]),
               dict(plan, rows=[dict(ROW, layer='integration')]),
               dict(plan, rows=[dict(ROW, test='TODO')]),
               dict(plan, rows=[dict(ROW, extra='hidden')]),
               dict(plan, secret='hidden')]
        for p in bad:
            with self.subTest(p=p), self.assertRaises(ValueError):
                validate_design(p, ['R1'], DIGEST)
        for ids, digest in [(['R1', 'R1'], DIGEST), (['R2'], DIGEST), (['R1'], 'x')]:
            with self.assertRaises(ValueError):
                validate_design(plan, ids, digest)


class GraphTests(unittest.TestCase):
    def test_valid_and_readiness(self):
        g = graph()
        self.assertEqual([], cli.validate(g))
        self.assertEqual(['TV'], cli.ready_tasks(g))
        g['tasks'][1]['status'] = 'done'
        self.assertNotIn('T2', cli.ready_tasks(g))
        self.assertTrue(cli.start_guard_errors(g, g['tasks'][2]))
        g['tasks'][0]['status'] = 'integrated'
        self.assertIn('T2', cli.ready_tasks(g))

    def test_miswired(self):
        for change in (lambda g: g['verification_design'].update(task='missing'),
                       lambda g: g['tasks'][1].update(blocked_by=[]),
                       lambda g: g['verification_design'].update(consumers=['T1', 'missing']),
                       lambda g: g['verification_design'].update(consumers=['T1', 'T1']),
                       lambda g: g['verification_design'].update(consumers=['TV'])):
            g = graph()
            change(g)
            self.assertTrue(cli.validate(g))
            self.assertEqual([], cli.ready_tasks(g))
            self.assertTrue(cli.start_guard_errors(g, g['tasks'][1]))

    def test_empty_coverage(self):
        with self.assertRaises(ValueError):
            validate_design(dict(version=1, inputs_sha256=DIGEST, rows=[]), [], DIGEST)

    def test_collision_and_duplicate_tasks(self):
        for mutate in (lambda g: g.update(questions=[dict(id='TV', answered=True)]),
                       lambda g: g['tasks'].append(dict(g['tasks'][0]))):
            g = graph()
            mutate(g)
            g['tasks'][1]['status'] = 'done'
            self.assertTrue(cli.validate(g))
            self.assertEqual([], cli.ready_tasks(g))
            self.assertTrue(cli.start_guard_errors(g, g['tasks'][2]))

    def test_design_task_requires_satisfying_status(self):
        for status in ('ready', 'done', 'integrated', 'verified'):
            g = graph()
            g['tasks'][0]['status'] = status
            g['tasks'][1]['status'] = 'done'
            expected = status in ('integrated', 'verified', 'done')
            self.assertEqual(expected, 'T2' in cli.ready_tasks(g))
            self.assertEqual(expected, not cli.start_guard_errors(g, g['tasks'][2]))

    def test_malformed_participating_dependencies(self):
        for value in (1, {'TV': 1}, [['TV']], [dict(id='TV')], [1], 'TV'):
            for index in (0, 1, 2):
                g = graph()
                g['tasks'][index]['blocked_by'] = value
                with self.subTest(value=value, index=index):
                    self.assertTrue(cli.validate(g))
                    self.assertEqual([], cli.ready_tasks(g))
                    self.assertTrue(cli.start_guard_errors(g, g['tasks'][2]))

    def test_dispatch_refuses_shortcut(self):
        g = graph()
        g['tasks'][1]['status'] = 'done'
        args = argparse.Namespace(dry_run=True, plan='synthetic', binary='/synthetic',
                                  base='a' * 40, worktree_root=None, task=['T2'])
        with patch.object(cli, 'answer_policy_hash', return_value=None), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(1, cli.dispatch_plan(args, g, '/synthetic'))
        self.assertIn('not ready', output.getvalue())

    def test_legacy(self):
        g = graph()
        del g['verification_design']
        self.assertEqual([], cli.validate(g))
