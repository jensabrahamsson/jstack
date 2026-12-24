#!/usr/bin/env python3
"""Opt-in local trusted-packet experiment runner. Results require independent review.

This is not a security boundary: Codex sandbox enforcement is unproven, and
post-run repository checks cannot detect writes elsewhere or network access.
"""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import signal
import stat
import subprocess
import sys
import threading

FILES = ('REQUIREMENTS.md', 'Interface.md', 'Engineering.md', 'Brief.md')
MAKEITSO = str(Path(__file__).resolve().with_name('makeitso'))
STAGE = 'input'
CREATED_OUT = None
PROMPT = 'Read Brief.md and work only in candidate/. Do not commit or change Git configuration.'


def run(argv, cwd, env, timeout=120):
    p = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    buffers = [bytearray(), bytearray()]
    exceeded = threading.Event()
    def drain(stream, buffer):
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            if len(buffer) + len(chunk) > 4 * 1024 * 1024:
                exceeded.set()
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                break
            buffer.extend(chunk)
        stream.close()
    threads = [threading.Thread(target=drain, args=(p.stdout, buffers[0])),
               threading.Thread(target=drain, args=(p.stderr, buffers[1]))]
    for thread in threads: thread.start()
    try:
        p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        for thread in threads: thread.join()
        raise ValueError('process timed out: ' + Path(argv[0]).name)
    for thread in threads: thread.join(timeout=1)
    if any(thread.is_alive() for thread in threads):
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        for thread in threads: thread.join(timeout=1)
        if any(thread.is_alive() for thread in threads):
            raise ValueError('subprocess descendants retained output pipes')
    if exceeded.is_set():
        raise ValueError('process output limit exceeded: ' + Path(argv[0]).name)
    if p.returncode:
        raise ValueError('process failed (%s): %s' % (p.returncode, Path(argv[0]).name))
    return bytes(buffers[0])


def regular(path):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 65536:
        raise ValueError('input must be a small nonlinked regular file: ' + str(path))
    data = path.read_bytes()
    data.decode('utf-8')
    if b'\x00' in data:
        raise ValueError('input must be text: ' + str(path))
    return data


def main():
    global STAGE, CREATED_OUT
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--packet', required=True)
    p.add_argument('--out', required=True)
    p.add_argument('--binary', required=True)
    p.add_argument('--allow-isolated-git', action='store_true', required=True)
    a = p.parse_args()
    for value in (a.packet, a.out, a.binary):
        if not os.path.isabs(value) or os.path.realpath(value) != value:
            raise ValueError('paths must be absolute, canonical and nonlinked')
    packet, out, binary = map(Path, (a.packet, a.out, a.binary))
    if not packet.is_dir() or not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError('packet directory or executable binary missing')
    if set(x.name for x in packet.iterdir()) != set(FILES):
        raise ValueError('packet must contain exactly the four named inputs')
    inputs = {name: regular(packet / name) for name in FILES}
    out.mkdir(mode=0o700)  # refuses reuse
    CREATED_OUT = out
    STAGE = 'seed'
    repo, home = out / 'repo', out / 'home'
    repo.mkdir(); home.mkdir()
    env = {k: os.environ[k] for k in ('LANG', 'LC_ALL', 'TMPDIR', 'USER', 'LOGNAME') if k in os.environ}
    env['PATH'] = '/usr/bin:/bin'
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / '.config'), GIT_CONFIG_NOSYSTEM='1',
               GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0', GIT_AUTHOR_NAME='Local Lab',
               GIT_AUTHOR_EMAIL='lab@localhost', GIT_COMMITTER_NAME='Local Lab', GIT_COMMITTER_EMAIL='lab@localhost')
    def git(*args):
        return run(['git', '-C', str(repo), '-c', 'core.hooksPath=' + str(home / 'no-hooks'), *args], repo, env).decode().strip()
    (home / 'empty-template').mkdir()
    git('init', '-q', '-b', 'main', '--template=' + str(home / 'empty-template'))
    for name, data in inputs.items():
        (repo / name).write_bytes(data)
    git('add', '--', *FILES); git('commit', '-q', '-m', 'Seed trusted packet')
    base = git('rev-parse', 'HEAD')
    git_config = (repo / '.git' / 'config').read_bytes()
    STAGE = 'dispatch'
    text = inputs['REQUIREMENTS.md'].decode('utf-8')
    requirements = sorted(set(re.findall(r'(?<![A-Za-z0-9])R[0-9]+(?![A-Za-z0-9])', text)))
    criteria = sorted(set(re.findall(r'(?<![A-Za-z0-9])AC[0-9]+(?![A-Za-z0-9])', text)))
    if not requirements or not criteria:
        raise ValueError('REQUIREMENTS.md must contain at least one R and AC identifier')
    def task(tid, title, scope, blocked):
        return dict(id=tid, title=title, traces_to=requirements, acceptance_criteria=criteria,
                    blocked_by=blocked, scope=[scope], status='ready' if not blocked else 'blocked',
                    branch=None, base_sha=None, tip_sha=None, worktree=None, review=None,
                    verifications=[], repair={'max_attempts': 3, 'attempts': []}, landed=None)
    plan = out / 'PLAN.md'
    graph = dict(version=1, questions=[], tasks=[task('T1', 'candidate', 'candidate/', []),
                                                   task('T2', 'review', 'review/', ['T1'])])
    plan.write_text('# Local lab plan\n\n```jstack-graph\n' + json.dumps(graph, indent=2) + '\n```\n')
    prefix = [MAKEITSO, '--repo', str(repo), '--plan', str(plan)]
    def make(*args):
        return run(prefix + list(args), out, env)
    make('validate')
    if make('ready').decode().splitlines() != ['T1']:
        raise ValueError('expected only T1 ready')
    dispatch = json.loads(make('dispatch', '--dry-run', '--task', 'T1', '--vendor', 'codex',
                               '--model', 'gpt-6.1-terra', '--binary', str(binary), '--allow-commit', '--json'))
    wt = out / 'repo-wt' / 't1-candidate'
    rows = dispatch.get('tasks', [])
    if len(rows) != 1:
        raise ValueError('dispatch must return exactly T1')
    row = rows[0]; agent = row.get('agent') or {}
    expected = [str(binary), 'exec', '-s', 'workspace-write', '--ignore-user-config', '-C', str(wt),
                '-m', 'gpt-6.1-terra', '<brief for T1>']
    if (dispatch.get('dry_run') is not True or dispatch.get('base') != base or
        row.get('task') != 'T1' or row.get('scope') != ['candidate/'] or row.get('base') != base or
        row.get('branch') != 't1-candidate' or row.get('worktree') != str(wt) or
        row.get('start_ok') is not True or row.get('start_refusals') != [] or row.get('agent_refusal') is not None or
        agent.get('profile') != 'build' or agent.get('vendor') != 'codex' or agent.get('binary') != str(binary) or
        agent.get('argv') != expected):
        raise ValueError('dispatch did not match trusted start and agent contract')
    dispatch_evidence = {'dry_run': True, 'task': 'T1', 'base': base, 'branch': row['branch'],
                         'worktree': row['worktree'], 'start_ok': True, 'start_refusals': [],
                         'agent_refusal': None, 'agent_argv': expected}
    dispatch_path = out / 'dispatch.json'
    dispatch_path.write_text(json.dumps(dispatch_evidence, indent=2) + '\n')
    dispatch_saved = dispatch_path.read_bytes()
    STAGE = 'start'
    start_output = make('start', 'T1', '--branch', 't1-candidate', '--base', base, '--worktree', str(wt), '--create').decode().strip()
    if start_output != 'T1: in_progress (branch t1-candidate, base ' + base + ')':
        raise ValueError('unexpected start summary')
    if git('rev-parse', 'HEAD') != base or git('remote') or not wt.is_dir():
        raise ValueError('sandbox changed during start')
    if run(['git', '-C', str(wt), 'rev-parse', 'HEAD'], wt, env).decode().strip() != base:
        raise ValueError('worktree base mismatch')
    def check_attachment():
        for directory, branch in ((repo, 'main'), (wt, 't1-candidate')):
            def inspect(*args):
                return run(['git', '-C', str(directory), *args], directory, env).decode().strip()
            if inspect('symbolic-ref', '--short', 'HEAD') != branch or inspect('rev-parse', '--path-format=absolute', '--git-common-dir') != str(repo / '.git'):
                raise ValueError('branch or git common directory mismatch')
    check_attachment()
    plan_after_start = plan.read_bytes()
    config_after_start = run(['git', '-C', str(wt), 'config', '--list', '--show-origin'], wt, env)
    if make('ready').strip():
        raise ValueError('unexpected ready task after start')
    argv = expected[:-1] + ['-c', 'model_reasoning_effort="high"', '--ephemeral', '--no-subagents', '--json', PROMPT]
    launch_path = out / 'launch.json'
    launch_path.write_text(json.dumps({'task': 'T1', 'base': base, 'start_summary': start_output,
        'argv': argv, 'requested_model': 'gpt-6.1-terra', 'reasoning_effort': 'high'}, indent=2) + '\n')
    launch_saved = launch_path.read_bytes()
    agent_env = dict(env, HOME=os.environ.get('HOME', str(home)))
    STAGE = 'worker'
    result = run(argv, wt, agent_env, timeout=1800)
    STAGE = 'verification'
    events = []
    for line in result.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            raise ValueError('invalid event stream')
        if not isinstance(event, dict) or not isinstance(event.get('type'), str):
            raise ValueError('invalid event')
        events.append(event['type'])
    if (len(events) < 3 or events[:2] != ['thread.started', 'turn.started'] or
        events[-1] != 'turn.completed' or events.count('thread.started') != 1 or
        events.count('turn.started') != 1 or events.count('turn.completed') != 1 or
        any(x in ('turn.failed', 'error') for x in events)):
        raise ValueError('incomplete or failed event stream')
    if git('rev-parse', 'HEAD') != base or git('remote') or run(['git', '-C', str(wt), 'rev-parse', 'HEAD'], wt, env).decode().strip() != base:
        raise ValueError('HEAD or remotes changed')
    status = run(['git', '-C', str(wt), 'status', '--porcelain=v1', '-z', '--untracked-files=all'], wt, env)
    entries = status.split(b'\0')
    if any(entry and (len(entry) < 4 or not entry[3:].startswith(b'candidate/')) for entry in entries):
        raise ValueError('out-of-scope worktree changes')
    check_attachment()
    if dispatch_path.read_bytes() != dispatch_saved or launch_path.read_bytes() != launch_saved:
        raise ValueError('launch evidence changed')
    if plan.read_bytes() != plan_after_start or make('ready').strip():
        raise ValueError('plan or readiness changed during worker run')
    if (repo / '.git' / 'config').read_bytes() != git_config or run(['git', '-C', str(wt), 'config', '--list', '--show-origin'], wt, env) != config_after_start:
        raise ValueError('repository config changed')
    if run(['git', '-C', str(wt), 'diff', '--cached', '--name-only'], wt, env).strip():
        raise ValueError('staged changes refused')
    refs = git('show-ref').splitlines()
    if sorted(refs) != sorted([base + ' refs/heads/main', base + ' refs/heads/t1-candidate']):
        raise ValueError('unexpected refs')
    if git('status', '--porcelain', '--untracked-files=all') or set(p.name for p in repo.iterdir()) != set(FILES) | {'.git'}:
        raise ValueError('seed repository changed')
    for child in wt.iterdir():
        if child.name not in (*FILES, '.git', 'candidate'):
            raise ValueError('out-of-scope worktree entry')
    for name, data in inputs.items():
        if regular(wt / name) != data or regular(repo / name) != data:
            raise ValueError('seed input changed')
    candidate = wt / 'candidate'
    if not candidate.is_dir() or candidate.is_symlink() or not any(p.is_file() for p in candidate.rglob('*')):
        raise ValueError('candidate missing or empty')
    for path in candidate.rglob('*'):
        if path.is_symlink() or (not path.is_dir() and (not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > 16 * 1024 * 1024)):
            raise ValueError('candidate contains linked or special file')
    evidence = {'status': 'generated_unverified', 'base': base, 'exit_code': 0,
                'input_sha256': {n: hashlib.sha256(d).hexdigest() for n, d in inputs.items()},
                'event_types': events, 'event_stream_sha256': hashlib.sha256(result).hexdigest(),
                'worktree': str(wt), 'start_ok': True, 'start_summary': start_output, 'task': 'T1', 'worker': 'codex',
                'requested_model': 'gpt-6.1-terra', 'model_attested': False, 'reasoning_effort': 'high',
                'candidate_sha256': {str(p.relative_to(candidate)): hashlib.sha256(p.read_bytes()).hexdigest()
                                     for p in candidate.rglob('*') if p.is_file()},
                'sandbox_enforcement': 'unproven'}
    (out / 'evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')
    print(json.dumps(evidence, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        if CREATED_OUT is not None:
            try:
                (CREATED_OUT / 'failure.json').write_text(json.dumps({'status': 'refused', 'stage': STAGE, 'reason': 'check_or_process_failed'}) + '\n')
            except OSError:
                pass
        print('lab build refused at %s: %s' % (STAGE, exc), file=sys.stderr)
        sys.exit(1)
