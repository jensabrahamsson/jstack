"""Opt-in coverage gate over a trusted plan and external runner evidence."""
import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_json(data):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate JSON key: ' + key)
            result[key] = value
        return result
    return json.loads(data, object_pairs_hook=pairs, parse_constant=lambda x: (_ for _ in ()).throw(ValueError('invalid JSON constant')))


def string(value):
    return isinstance(value, str) and bool(value.strip())


def run(args):
    report = {'result': 'FAIL', 'executable_result': 'FAIL', 'requirements': [], 'open': [], 'errors': [], 'evidence_sha256': {}}
    try:
        plan_bytes = Path(args.coverage_plan).read_bytes()
        report['plan_sha256'] = digest(plan_bytes)
        plan = read_json(plan_bytes)
        if not isinstance(plan, dict) or set(plan) != {'version', 'requirements', 'open'} or type(plan['version']) is not int or plan['version'] != 1:
            raise ValueError('invalid plan shape or version')
        reqs, opens = plan['requirements'], plan['open']
        if not isinstance(reqs, list) or not reqs or not isinstance(opens, list) or any(not string(x) for x in opens) or len(set(opens)) != len(opens):
            raise ValueError('invalid requirements or open questions')
        report['open'] = opens
        expected, ids = {}, set()
        for req in reqs:
            if not isinstance(req, dict) or set(req) != {'id', 'tests', 'suite'}:
                raise ValueError('invalid requirement shape')
            rid, suite, tests = req['id'], req['suite'], req['tests']
            if not string(rid) or rid in ids or not string(suite) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', suite) or suite in ('.', '..'):
                raise ValueError('invalid or duplicate requirement ID or unsafe suite')
            if not isinstance(tests, list) or not tests or any(not string(t) for t in tests) or len(set(tests)) != len(tests):
                raise ValueError('invalid or duplicate tests')
            ids.add(rid)
            expected.setdefault(suite, set()).update(tests)
        if ids.intersection(opens):
            raise ValueError('open question overlaps active requirement ID')
        artifact = Path(args.artifact).read_bytes()
        import io
        with zipfile.ZipFile(io.BytesIO(artifact)) as archive:
            if archive.testzip() is not None:
                raise ValueError('corrupt artifact ZIP')
        report['artifact_sha256'] = digest(artifact)
        root = Path(args.evidence)
        if root.is_symlink() or not root.is_dir():
            raise ValueError('evidence directory missing or unsafe')
        extras = set(p.name for p in root.iterdir()) - set(expected)
        if extras:
            report['errors'].append('unaccounted evidence: ' + ', '.join(sorted(extras)))
        outcomes = {}
        for suite, names in expected.items():
            outcomes[suite] = {name: 'missing' for name in names}
            folder = root / suite
            loaded = False
            try:
                if folder.is_symlink() or not folder.is_dir():
                    raise ValueError('missing or unsafe suite directory')
                if set(p.name for p in folder.iterdir()) != {'results.json'}:
                    raise ValueError('missing or unaccounted suite evidence')
                file = folder / 'results.json'
                if file.is_symlink() or not file.is_file():
                    raise ValueError('missing or unsafe results.json')
                raw = file.read_bytes()
                loaded = True
                report['evidence_sha256'][suite] = digest(raw)
                data = read_json(raw)
                if not isinstance(data, dict) or data.get('sha256') != report['artifact_sha256'] or data.get('error') is not None or data.get('result') not in ('PASS', 'FAIL') or not isinstance(data.get('checks'), list):
                    raise ValueError('invalid, stale, or failed suite result')
                seen = set()
                for check in data['checks']:
                    if not isinstance(check, dict) or not string(check.get('name')) or type(check.get('pass')) is not bool:
                        raise ValueError('invalid check')
                    if check.get('skip') is True or check.get('skipped') is True or str(check.get('status', '')).lower() in ('skip', 'skipped'):
                        raise ValueError('skipped check')
                    name = check['name']
                    if name in seen or name not in names:
                        raise ValueError('duplicate or unaccounted check: ' + name)
                    seen.add(name)
                    outcomes[suite][name] = 'pass' if check['pass'] else 'failed'
                if seen != names:
                    report['errors'].append(suite + ': missing checks')
                failed = any(outcomes[suite][name] == 'failed' for name in names)
                if failed or data['result'] != 'PASS':
                    report['errors'].append(suite + ': failed suite or checks')
            except (OSError, ValueError, UnicodeError) as exc:
                report['errors'].append(suite + ': ' + str(exc))
                outcomes[suite] = {name: 'failed' if loaded else 'missing' for name in names}
        for req in reqs:
            checks = [{'name': name, 'status': outcomes[req['suite']][name]} for name in req['tests']]
            report['requirements'].append({'id': req['id'], 'suite': req['suite'], 'checks': checks,
                'result': 'PASS' if all(c['status'] == 'pass' for c in checks) else 'FAIL'})
        executable_pass = not report['errors'] and all(r['result'] == 'PASS' for r in report['requirements'])
        report['executable_result'] = 'PASS' if executable_pass else 'FAIL'
        if executable_pass and not opens:
            report['result'] = 'PASS'
    except (OSError, ValueError, UnicodeError, zipfile.BadZipFile, RuntimeError) as exc:
        report['errors'].append(str(exc))
    try:
        with open(args.out, 'x', encoding='utf-8') as output:
            json.dump(report, output, indent=2, sort_keys=True)
            output.write('\n')
    except OSError as exc:
        print('error writing report: %s' % exc, file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0 if report['result'] == 'PASS' else 1
