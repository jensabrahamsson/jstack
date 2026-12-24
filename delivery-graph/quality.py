"""Project-configurable quality checks for the delivery graph.

Provider-independent core: deterministic commands and independent agent
reviews are described by a version-controlled project policy
(``.jstack/quality.json``), resolved checks are evaluated against the
existing verification/review evidence in the plan graph, and a CI gate
reports machine-readable blockers. Projects without a policy are a
no-op here, preserving pre-existing behavior exactly.

Trust boundary: in CI nothing the change can write is trusted. The gate
reads the policy from the protected base, selects checks from the real
BASE..HEAD diff, reruns commands itself and accepts review evidence only
from a store outside the work tree, bound to HEAD, base, policy hash,
skill, runner, run id and the policy sources. It cannot prove an AI
reviewer actually read the diff; repository settings must require the
gate and protect the policy and workflows. See
``reference/quality-checks-design.md``.
"""

import fnmatch
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid

import enforcer

POLICY_VERSION = 1
# Shared candidate verification context (DESIGN-SHARED-CANDIDATE section 2).
CONTEXT_VERSION = 1
# Child-env variables that change how a command behaves (locale, time
# zone). PATH/HOME/TMPDIR vary per shell, so they are left out.
CONTEXT_ENV_FINGERPRINT = ("LANG", "LC_ALL", "TZ")
POLICY_REL_PATH = ".jstack/quality.json"
PROPOSALS_REL_PATH = ".jstack/quality.proposed.json"
POLICY_ENV = "JSTACK_QUALITY_POLICY"
SCOPES = ("planning", "tests", "implementation")
CHECK_KINDS = ("command", "review")
CHECK_STAGES = ("task", "candidate")
# Finding severities, fixed: blocker/major block (a pass verdict carrying
# one is a fail); minor/advisory/info stay visible without blocking. Any
# other severity makes the result malformed (fails closed).
SEVERITIES = ("blocker", "major", "minor", "advisory", "info")
BLOCKING_SEVERITIES = ("blocker", "major")
DEFAULT_PLANNING_PATHS = ("*.md", "**/*.md", "docs/**")
UNSET = object()  # "argument not given", distinct from None

_POLICY_FIELDS = ("version", "required", "sources", "authorization", "protected_paths",
                  "checks", "readiness")
_SOURCES_FIELDS = ("requirements", "plan", "decisions")
_AUTH_FIELDS = ("default_scope", "tasks", "planning_paths", "test_paths")
_CHECK_FIELDS = ("id", "kind", "mandatory", "stage", "criteria", "applies_to",
                 "command", "skill", "runner", "runners", "timeout_seconds", "result", "required_passes")
_APPLIES_FIELDS = ("tasks", "globs")
_SKILL_RE = re.compile(r"^[^@\s]+@[^@\s]+$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def policy_hash(policy):
    """SHA-256 of the canonical policy JSON, or None without a policy."""
    if not isinstance(policy, dict):
        return None
    canonical = json.dumps(policy, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def canonical_json(value):
    """Canonical JSON text: sorted keys, no whitespace, ASCII only."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_sha256(check):
    """SHA-256 of the canonical JSON of one effective check object (origin included)."""
    return _sha256_text(canonical_json(check))


def platform_id():
    """Where a run happened: OS and CPU architecture. Evidence never carries across it."""
    return "%s/%s" % (sys.platform, platform.machine())


def verification_context(candidate_sha, check, argv, timeout_seconds, policy_sha256,
                         sources, env, runner, expected, covers):
    """The verification context a shared candidate run is bound to, as a dict.

    ``check`` is the effective check object (None for a free argv run).
    ``env`` is the cleaned child environment: only its key names and the
    locale/time-zone values are recorded, never other values. ``expected``
    is an iterable of (task_id, tip_sha, review_sha or None) and
    ``covers`` maps task id to criteria. Pure: no git, no I/O.
    """
    env = env or {}
    fingerprint = [[key, env[key]] for key in CONTEXT_ENV_FINGERPRINT if key in env]
    return {
        "v": CONTEXT_VERSION,
        "candidate_sha": candidate_sha,
        "check_id": check.get("id") if check else None,
        "check_sha256": check_sha256(check) if check else None,
        "argv": list(argv),
        "timeout_seconds": timeout_seconds,
        "policy_sha256": policy_sha256,
        "sources": sources,
        "env_keys": sorted(env),
        "env_sha256": _sha256_text(canonical_json(fingerprint)),
        "platform": platform_id(),
        "runner": runner,
        "expected": sorted([list(row) for row in expected]),
        "covers": {tid: sorted(set(criteria)) for tid, criteria in sorted(covers.items())},
    }


def context_key(context):
    """Identity of a verification context: "sha256:" + digest of its canonical JSON."""
    return "sha256:" + _sha256_text(canonical_json(context))


def _git_command(repo):
    # Policy, source digests and changed files must describe the same original objects.
    return ["git", "--no-replace-objects", "-C", repo]


def _git_text(repo, args, timeout=30):
    try:
        proc = subprocess.run(_git_command(repo) + list(args),
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def diff_files(repo, base, head):
    """Files changed base..head, or None when the diff cannot be read.

    Rename detection is off, so both sides of a rename are listed (moving
    ``src/x.py`` to ``lib/x.py`` still touches ``src/``), and paths are
    NUL-separated and never quoted, so a non-ASCII name is matched in its
    real spelling.
    """
    if not repo or not base or not head:
        return None
    # Plan-controlled revisions must never be parsed as git-diff options
    # (e.g. base="--output=/path" would write an arbitrary file and hide
    # the real diff): fail closed on any dash-leading revision.
    if not isinstance(base, str) or not isinstance(head, str) \
            or base.startswith("-") or head.startswith("-"):
        return None
    try:
        proc = subprocess.run(_git_command(repo) + [
            "-c", "core.quotePath=false", "diff", "--name-only", "-z", "--no-renames",
            base, head, "--"], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return [raw.decode("utf-8", "surrogateescape")
            for raw in proc.stdout.split(b"\0") if raw]


def git_head(repo):
    """Full SHA of HEAD in ``repo``, or None."""
    out = _git_text(repo, ["rev-parse", "HEAD"]) if repo else None
    return out.strip() if out else None


def source_paths(policy):
    """Sorted, de-duplicated paths named in ``policy.sources``."""
    paths = set()
    for value in ((policy or {}).get("sources") or {}).values():
        if isinstance(value, str) and value.strip():
            paths.add(value.strip())
        elif isinstance(value, list):
            paths.update(v.strip() for v in value if isinstance(v, str) and v.strip())
    return sorted(paths)


def source_hashes(repo, policy, rev="HEAD"):
    """{path: sha256 of the file at ``rev``, or "absent"} for every policy source.

    Evidence binds to this map: a changed requirement or decision
    document makes earlier evidence stale. None without sources.
    """
    paths = source_paths(policy)
    if not paths:
        return None
    out = {}
    for path in paths:
        data = None
        if repo and rev:
            try:
                proc = subprocess.run(_git_command(repo) + ["show", "%s:%s" % (rev, path)],
                                      capture_output=True, timeout=30)
                if proc.returncode == 0:
                    data = proc.stdout
            except (OSError, subprocess.SubprocessError):
                data = None
        out[path] = hashlib.sha256(data).hexdigest() if data is not None else "absent"
    return out


def evidence_dir_error(repo, directory):
    """Why ``directory`` cannot be a trusted evidence store, or None."""
    if not directory or not os.path.isdir(directory):
        return "evidence dir %r does not exist" % (directory,)
    top = _git_text(repo, ["rev-parse", "--show-toplevel"]) if repo else None
    roots = {os.path.realpath(repo)} if repo else set()
    if top and top.strip():
        roots.add(os.path.realpath(top.strip()))
    target = os.path.realpath(directory)
    for root in roots:
        try:
            inside = os.path.commonpath([root, target]) == root
        except ValueError:
            inside = False
        if inside:
            return ("evidence dir %s is inside the checked-out work tree %s; the change "
                    "under test could write it" % (target, root))
    return None


def _read_policy_file(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return enforcer.parse_strict_json(handle.read()), []
    except FileNotFoundError:
        return None, None  # absent sentinel: (None, None)
    except (OSError, ValueError) as exc:
        return None, ["policy %s: unreadable or malformed JSON (%s)" % (path, exc)]


def resolve_policy(repo, policy_arg=None, base_sha=None, environ=None):
    """Resolve the project policy. Returns a result dict.

    Precedence: explicit path (argument, then JSTACK_QUALITY_POLICY),
    then `--policy-base` in git, then the working-tree file. ``state``
    is ``absent``, ``ok`` or ``invalid``; absent is distinct from a
    required-but-missing policy (callers combine ``required`` with
    ``state``). Never raises.
    """
    environ = os.environ if environ is None else environ
    explicit = policy_arg or environ.get(POLICY_ENV) or None
    result = {"state": "absent", "policy": None, "errors": [], "hash": None,
              "source": None, "version": None, "path": POLICY_REL_PATH}
    text = None
    if explicit:
        result["source"] = "explicit"
        result["path"] = explicit
        data, errors = _read_policy_file(explicit)
        if errors is None:
            return result  # explicitly named but absent: state stays absent
        if errors:
            result.update(state="invalid", errors=errors)
            return result
        return _finish(result, data)
    if base_sha and repo:
        result["source"] = "base:%s" % base_sha
        text = _git_text(repo, ["show", "%s:%s" % (base_sha, POLICY_REL_PATH)])
        if text is None:
            # No policy at base: absent (not an error; CI compares with head).
            return result
        try:
            data = enforcer.parse_strict_json(text)
        except ValueError as exc:
            result.update(state="invalid",
                          errors=["policy at %s: malformed JSON (%s)" % (base_sha, exc)])
            return result
        return _finish(result, data)
    if repo:
        path = os.path.join(repo, POLICY_REL_PATH)
        if os.path.isfile(path):
            result["source"] = "worktree"
            data, errors = _read_policy_file(path)
            if errors:
                result.update(state="invalid", errors=errors)
                return result
            return _finish(result, data)
    return result


def _finish(result, data):
    errors = validate_policy(data)
    if errors:
        result.update(state="invalid", errors=errors, policy=None)
        return result
    result.update(state="ok", policy=data, hash=policy_hash(data),
                  version=data.get("version"))
    return result


def _str_list(value):
    return isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)


def validate_check(check, prefix="check"):
    """Errors for one check object (policy or run-specific); [] when valid."""
    errors = []
    if not isinstance(check, dict):
        return ["%s must be an object" % prefix]
    unknown = sorted(set(check) - set(_CHECK_FIELDS))
    if unknown:
        errors.append("%s: unknown field(s) %s (want %s)"
                      % (prefix, ", ".join(unknown), ", ".join(_CHECK_FIELDS)))
    cid = check.get("id")
    if not isinstance(cid, str) or not cid.strip():
        errors.append("%s.id must be a non-empty string" % prefix)
    kind = check.get("kind")
    if kind not in CHECK_KINDS:
        errors.append("%s.kind must be one of %s" % (prefix, ", ".join(CHECK_KINDS)))
    if not isinstance(check.get("mandatory"), bool):
        errors.append("%s.mandatory must be a boolean" % prefix)
    if check.get("stage") not in CHECK_STAGES:
        errors.append("%s.stage must be one of %s" % (prefix, ", ".join(CHECK_STAGES)))
    if not _str_list(check.get("criteria")) or not check.get("criteria"):
        errors.append("%s.criteria must be a non-empty list of criterion ids" % prefix)
    applies = check.get("applies_to")
    if applies is not None:
        if not isinstance(applies, dict):
            errors.append("%s.applies_to must be an object" % prefix)
        else:
            unknown_a = sorted(set(applies) - set(_APPLIES_FIELDS))
            if unknown_a:
                errors.append("%s.applies_to: unknown field(s) %s (want %s)"
                              % (prefix, ", ".join(unknown_a), ", ".join(_APPLIES_FIELDS)))
            for field in _APPLIES_FIELDS:
                if field in applies and not _str_list(applies[field]):
                    errors.append("%s.applies_to.%s must be a list of strings" % (prefix, field))
    if kind == "command":
        command = check.get("command")
        if not _str_list(command) or not command:
            errors.append("%s.command must be a non-empty argv list for a command check" % prefix)
        if "skill" in check:
            errors.append("%s.skill is only valid for a review check" % prefix)
        if "result" in check:
            errors.extend(enforcer.validate_result(check["result"], prefix + ".result"))
    if kind == "review":
        if "result" in check:
            errors.append("%s.result is only valid for a command check" % prefix)
        skill = check.get("skill")
        if not isinstance(skill, str) or not _SKILL_RE.match(skill or ""):
            errors.append("%s.skill must be 'name@version' for a review check" % prefix)
        if "command" in check:
            errors.append("%s.command is only valid for a command check" % prefix)
        for field in ("runner", "runners"):
            if field in check and not _str_list(check[field] if field == "runners" else [check[field]]):
                errors.append("%s.%s must name runner(s)" % (prefix, field))
    if "required_passes" in check:
        count = check["required_passes"]
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 10:
            errors.append("%s.required_passes must be an integer from 1 to 10" % prefix)
        if kind != "command" or check.get("stage") != "task":
            errors.append("%s.required_passes is only valid for task-stage command checks" % prefix)
    timeout = check.get("timeout_seconds")
    if timeout is not None and (not isinstance(timeout, (int, float))
                                or isinstance(timeout, bool) or timeout <= 0):
        errors.append("%s.timeout_seconds must be a positive number" % prefix)
    return errors


def validate_policy(policy):
    """Errors for a whole policy object; [] when valid. Fails closed."""
    errors = []
    if not isinstance(policy, dict):
        return ["policy must be a JSON object"]
    unknown = sorted(set(policy) - set(_POLICY_FIELDS))
    if unknown:
        errors.append("policy: unknown field(s) %s (want %s)"
                      % (", ".join(unknown), ", ".join(_POLICY_FIELDS)))
    if policy.get("version") != POLICY_VERSION:
        errors.append("policy.version must be %d" % POLICY_VERSION)
    if "required" in policy and not isinstance(policy.get("required"), bool):
        errors.append("policy.required must be a boolean")
    sources = policy.get("sources")
    if sources is not None:
        if not isinstance(sources, dict):
            errors.append("policy.sources must be an object")
        else:
            unknown_s = sorted(set(sources) - set(_SOURCES_FIELDS))
            if unknown_s:
                errors.append("policy.sources: unknown field(s) %s (want %s)"
                              % (", ".join(unknown_s), ", ".join(_SOURCES_FIELDS)))
            for field in _SOURCES_FIELDS:
                value = sources.get(field)
                if value is not None and not (isinstance(value, str) and value.strip()
                                               or _str_list(value)):
                    errors.append("policy.sources.%s must be a path or list of paths" % field)
    auth = policy.get("authorization")
    if auth is not None:
        if not isinstance(auth, dict):
            errors.append("policy.authorization must be an object")
        else:
            unknown_a = sorted(set(auth) - set(_AUTH_FIELDS))
            if unknown_a:
                errors.append("policy.authorization: unknown field(s) %s (want %s)"
                              % (", ".join(unknown_a), ", ".join(_AUTH_FIELDS)))
            if "default_scope" in auth and auth.get("default_scope") not in SCOPES:
                errors.append("policy.authorization.default_scope must be one of %s"
                              % ", ".join(SCOPES))
            tasks = auth.get("tasks")
            if tasks is not None:
                if not isinstance(tasks, dict):
                    errors.append("policy.authorization.tasks must be an object (task id -> scope)")
                else:
                    for tid, scope in tasks.items():
                        if scope not in SCOPES:
                            errors.append("policy.authorization.tasks[%r] must be one of %s"
                                          % (tid, ", ".join(SCOPES)))
            if "planning_paths" in auth and not _str_list(auth.get("planning_paths")):
                errors.append("policy.authorization.planning_paths must be a list of globs")
            if "test_paths" in auth and not _valid_test_paths(auth["test_paths"]):
                errors.append("authorization.test_paths needs unique literal, repo-relative file paths")
            if "test_paths" not in auth and (auth.get("default_scope") == "tests" or
                    (isinstance(tasks, dict) and "tests" in tasks.values())):
                errors.append("tests-only authorization requires authorization.test_paths")
    if "protected_paths" in policy and not _str_list(policy.get("protected_paths")):
        errors.append("policy.protected_paths must be a list of globs")
    if "readiness" in policy:
        import readiness
        errors.extend(readiness.validate(policy["readiness"]))
    checks = policy.get("checks")
    if checks is None:
        errors.append("policy.checks is required (use [] for a policy with no checks)")
    elif not isinstance(checks, list):
        errors.append("policy.checks must be a list")
    else:
        seen = set()
        for i, check in enumerate(checks):
            errors.extend(validate_check(check, "policy.checks[%d]" % i))
            cid = check.get("id") if isinstance(check, dict) else None
            if isinstance(cid, str):
                if cid in seen:
                    errors.append("policy.checks: duplicate check id %s" % cid)
                seen.add(cid)
    if not errors and policy.get("readiness"):
        errors.extend(readiness.check_links(policy["readiness"], checks))
    return errors


def validate_graph_quality(graph):
    """Errors for optional graph/task quality fields; [] when absent/valid."""
    errors = []
    quality = graph.get("quality") if isinstance(graph, dict) else None
    if quality is not None:
        if not isinstance(quality, dict):
            errors.append("quality must be an object")
        else:
            unknown = sorted(set(quality) - {"require_policy", "run_checks"})
            if unknown:
                errors.append("quality: unknown field(s) %s (want require_policy, run_checks)"
                              % ", ".join(unknown))
            if "require_policy" in quality and not isinstance(quality.get("require_policy"), bool):
                errors.append("quality.require_policy must be a boolean")
            for i, check in enumerate(quality.get("run_checks") or []):
                errors.extend(validate_check(check, "quality.run_checks[%d]" % i))
    for task in (graph.get("tasks") or []) if isinstance(graph, dict) else []:
        if not isinstance(task, dict):
            continue
        tid = task.get("id") or "?"
        scope = task.get("authorized_scope")
        if scope is not None and scope not in SCOPES:
            errors.append("%s: authorized_scope must be one of %s" % (tid, ", ".join(SCOPES)))
        for i, check in enumerate(task.get("run_checks") or []):
            errors.extend(validate_check(check, "%s: run_checks[%d]" % (tid, i)))
        for i, review in enumerate(task.get("quality_reviews") or []):
            prefix = "%s: quality_reviews[%d]" % (tid, i)
            if not isinstance(review, dict):
                errors.append("%s must be an object" % prefix)
                continue
            for field in ("check_id", "sha", "verdict", "skill"):
                if not review.get(field):
                    errors.append("%s missing %s" % (prefix, field))
            if review.get("sha") and not _SHA_RE.match(str(review["sha"])):
                errors.append("%s sha must be a full 40-hex SHA" % prefix)
            if review.get("verdict") not in ("pass", "fail", None):
                errors.append("%s verdict must be pass or fail" % prefix)
            if review.get("status") not in (None, "completed", "timeout", "error"):
                errors.append("%s status must be completed, timeout or error" % prefix)
    return errors


def policy_required(graph, resolved, require_flag=False):
    """True when a missing policy is a blocker rather than 'never opted in'."""
    if require_flag:
        return True
    quality = graph.get("quality") if isinstance(graph, dict) else None
    if isinstance(quality, dict) and quality.get("require_policy"):
        return True
    policy = resolved.get("policy") if resolved else None
    return bool(isinstance(policy, dict) and policy.get("required"))


def opted_in(graph, resolved):
    """True when quality rules apply at all; False preserves old behavior."""
    if resolved and resolved.get("state") in ("ok", "invalid"):
        return True
    if isinstance(graph, dict) and graph.get("quality"):
        return True
    for task in (graph.get("tasks") or []) if isinstance(graph, dict) else []:
        if isinstance(task, dict) and (task.get("quality_reviews") or task.get("run_checks")
                                       or task.get("authorized_scope") == "tests"):
            return True
        if isinstance(task, dict):
            for ver in task.get("verifications") or []:
                if isinstance(ver, dict) and ver.get("check_id"):
                    return True
    return False


def effective_checks(graph, policy, task=None):
    """Policy checks plus run-scoped additions (graph/task), origin-tagged."""
    out = []
    for check in (policy or {}).get("checks") or []:
        out.append(dict(check, origin="policy"))
    quality = graph.get("quality") if isinstance(graph, dict) else None
    if isinstance(quality, dict):
        for check in quality.get("run_checks") or []:
            if isinstance(check, dict):
                out.append(dict(check, origin="run"))
    if task is not None:
        for check in task.get("run_checks") or []:
            if isinstance(check, dict):
                out.append(dict(check, origin="run"))
    return out


DIFF_UNREADABLE = "unreadable"


def _glob_match(path, pattern):
    pattern = pattern.lstrip("/")
    if fnmatch.fnmatch(path, pattern):
        return True
    base = pattern.rstrip("/")
    if base.endswith("/**"):
        base = base[:-3]
    return path == base or path.startswith(base + "/")


def check_applies(check, task, changed=None):
    """Selection rule: applies_to tasks/globs; absent applies to the task.

    Globs are matched against ``changed`` (the actual diff paths) when
    given. ``DIFF_UNREADABLE`` fails closed (glob checks apply). Without
    a diff the task's declared scope is the only available stand-in.
    """
    applies = check.get("applies_to")
    if not isinstance(applies, dict) or not applies:
        return True
    if task.get("id") in (applies.get("tasks") or []):
        return True
    globs = applies.get("globs") or []
    if not globs:
        return False
    if changed == DIFF_UNREADABLE:
        return True
    if changed is not None:
        return any(_glob_match(path, pattern) for path in changed for pattern in globs)
    for entry in task.get("scope") or []:
        for pattern in globs:
            if fnmatch.fnmatch(entry, pattern) or fnmatch.fnmatch(entry.rstrip("/"), pattern.rstrip("/")):
                return True
            if entry == pattern or entry.startswith(pattern.rstrip("/") + "/") \
                    or pattern.rstrip("/").startswith(entry.rstrip("/") + "/"):
                return True
    return False


def applicable_checks(graph, policy, task, stage=None, changed=None):
    checks = [c for c in effective_checks(graph, policy, task)
              if check_applies(c, task, changed)]
    if stage:
        checks = [c for c in checks if c.get("stage") == stage]
    return checks


def _scope_rank(scope):
    return SCOPES.index(scope) if scope in SCOPES else len(SCOPES) - 1


def policy_authorized_scope(policy, task):
    """Scope the policy grants a task: the ceiling."""
    auth = (policy or {}).get("authorization") or {}
    tasks = auth.get("tasks") or {}
    if tasks.get(task.get("id")) in SCOPES:
        return tasks[task.get("id")]
    if auth.get("default_scope") in SCOPES:
        return auth["default_scope"]
    return "implementation"


def task_authorized_scope(policy, task):
    """Effective scope: the policy is the ceiling; a plan scope may only narrow it."""
    ceiling = policy_authorized_scope(policy, task)
    plan = task.get("authorized_scope")
    if plan in SCOPES and _scope_rank(plan) < _scope_rank(ceiling):
        return plan
    return ceiling


def _valid_test_paths(paths):
    return bool(_str_list(paths) and paths and len(set(paths)) == len(paths)
                and all(not re.search(r"[\\:*?\[\]\x00-\x1f]", path)
                        and not {"", ".", ".."}.intersection(path.split("/")) for path in paths))


def test_path_problem(repo, policy, base, head):
    """Check committed file names and modes, including both halves of renames."""
    paths = ((policy or {}).get("authorization") or {}).get("test_paths")
    if not _valid_test_paths(paths):
        return "tests-only authorization requires authorization.test_paths"
    unreadable = "tests-only diff needs two readable commit IDs"
    if not repo or not all(isinstance(s, str) and _SHA_RE.fullmatch(s) for s in (base, head)):
        return unreadable
    try:
        # git diff also accepts trees and tags. A grant names exact commit objects.
        git_cmd = _git_command(repo)
        kinds = subprocess.run(git_cmd + ["cat-file", "--batch-check=%(objecttype)"],
                               input=("%s\n%s\n" % (base, head)).encode("ascii"),
                               capture_output=True, timeout=30)
        if kinds.returncode or kinds.stdout.splitlines() != [b"commit", b"commit"]:
            return unreadable
        proc = subprocess.run(git_cmd + ["diff", "--raw", "-z", "--no-renames",
                               "--no-ext-diff", "--ignore-submodules=none", base, head, "--"],
                              capture_output=True, timeout=30)
        entries = proc.stdout.split(b"\0")
        if proc.returncode or entries.pop() or len(entries) % 2:
            return unreadable
        allowed = set(paths)
        for meta, raw in zip(entries[::2], entries[1::2]):
            old, new, _, _, status = meta.split()
            path = raw.decode("utf-8")
            if path not in allowed or (old, new, status) not in (
                    (b":000000", b"100644", b"A"), (b":100644", b"100644", b"M"),
                    (b":100755", b"100755", b"M")):
                return "tests-only authorization rejects path or mode: %r" % path
    except (OSError, ValueError, subprocess.SubprocessError):
        return unreadable
    return None


def planning_paths(policy):
    auth = (policy or {}).get("authorization") or {}
    paths = auth.get("planning_paths")
    return paths if _str_list(paths) and paths else list(DEFAULT_PLANNING_PATHS)


def _path_matches(path, patterns):
    """Protected and planning paths: the same glob forms as applies_to
    (``dir``, ``dir/`` and ``dir/**`` all cover the files below ``dir``)."""
    return any(_glob_match(path, pattern) for pattern in patterns)


# ----------------------------------------------------------------------
# Evidence evaluation
# ----------------------------------------------------------------------

def _criteria_covered(required, covered):
    required = set(required or [])
    covered = set(covered or [])
    return required.issubset(covered), sorted(required - covered)


def _command_evidence(task, check, revision, current_hash, sources_now=None):
    """(state, reason) for a command check; state pass/fail/missing/stale/untrusted."""
    records = [v for v in task.get("verifications") or []
               if isinstance(v, dict) and v.get("check_id") == check.get("id")]
    if not records:
        return "missing", "no cli-run evidence recorded for check %s" % check.get("id")
    count = check.get("required_passes", 1)
    if count > 1:
        # Delayed until evaluation: the CLI imports quality during startup.
        from jstack_cli import is_valid_cli_run_verification
        ids = set()
        for record in reversed(records):
            rid = record.get("run_id")
            criteria = record.get("criteria")
            ok = _str_list(criteria) and _criteria_covered(check.get("criteria"), criteria)[0]
            if isinstance(rid, str) and rid in ids:
                return "fail", "repeated run ID for %s" % check.get("id")
            stale = (record.get("revision") != revision or record.get("argv") != check.get("command")
                     or (current_hash and record.get("policy_sha256") != current_hash)
                     or (sources_now is not None and record.get("sources") != sources_now)
                     or not ok)
            if stale:
                if not ids:
                    return "stale", "latest evidence for %s is stale" % check.get("id")
                break
            if (not is_valid_cli_run_verification(record)
                    or not isinstance(rid, str) or not rid
                    or record.get("kind") != "cli-run" or record.get("result") != "pass"
                    or record.get("timed_out") is not False
                    or enforcer.map_exit(check.get("result"), record.get("exit_code")) != "pass"
                    or enforcer.enforcer_problem(check, record)):
                if not ids:
                    return "fail", "latest verification for %s failed or is incomplete" % check.get("id")
                break
            ids.add(rid)
            if len(ids) == count:
                return "pass", ""
        return "missing", "%d of %d consecutive passes for %s" % (len(ids), count, check.get("id"))
    usable = [v for v in records if not revision or v.get("revision") == revision]
    if revision and not usable:
        return "stale", ("evidence for %s is at old revision(s) %s, not %s"
                         % (check.get("id"),
                            ", ".join(sorted({str(v.get("revision")) for v in records})), revision))
    # A later strict run at this revision supersedes an earlier pass. Shared
    # candidate views are already reduced to the latest usable run by the caller.
    strict = (check.get("result") or {}).get("require_pass")
    if strict:
        runs = [v for v in usable if v.get("kind") == "cli-run"]
        if runs:
            usable = runs[-1:]
            if runs[0].get("shared_id") and len(runs) > 1:
                usable.insert(0, runs[0])
            for record in usable:
                if record.get("result") != "pass" or record.get("timed_out"):
                    return "fail", "latest verification for %s did not pass" % check.get("id")
                # A shared pass must not hide a contradictory task evaluation.
                problem = enforcer.enforcer_problem(check, record)
                if problem:
                    return "fail", problem
    sources_stale = False
    argv_mismatch = False
    usable_pass_missing = None
    for record in usable:
        if record.get("result") == "pass" and record.get("kind") == "cli-run" \
                and not record.get("timed_out"):
            if record.get("argv") != check.get("command"):
                argv_mismatch = True
                continue
            if current_hash and record.get("policy_sha256") != current_hash:
                continue
            if sources_now is not None and record.get("sources") != sources_now:
                sources_stale = True
                continue
            if not strict and enforcer.enforcer_problem(check, record):
                continue
            ok, missing_crit = _criteria_covered(check.get("criteria"), record.get("criteria"))
            if ok:
                return "pass", ""
            # Keep searching later passes: an earlier pass that missed
            # criteria must not hide a later pass that covers them.
            if usable_pass_missing is None or len(missing_crit) < len(usable_pass_missing):
                usable_pass_missing = missing_crit
            continue
    passes = [v for v in usable if v.get("result") == "pass" and not v.get("timed_out")]
    if passes and all(v.get("kind") != "cli-run" for v in passes):
        return "untrusted", ("evidence for %s is attested only (self-authored); "
                             "run it via run-verification or let CI rerun it" % check.get("id"))
    if argv_mismatch:
        return "stale", ("pass evidence for %s ran a different argv than the policy command %s"
                         % (check.get("id"), " ".join(check.get("command") or [])))
    if sources_stale:
        return "stale", ("evidence for %s is not bound to the current requirement/decision "
                         "sources (a source changed or the binding is missing)" % check.get("id"))
    if usable_pass_missing:
        # A pass that reached the criteria check was policy-bound; report
        # the real missing-criteria reason, not a hash claim.
        return "stale", ("pass evidence for %s does not cover criteria %s"
                         % (check.get("id"), ", ".join(usable_pass_missing)))
    if passes and current_hash:
        return "stale", ("pass evidence for %s is not bound to the current policy "
                         "hash %s" % (check.get("id"), current_hash))
    if any(v.get("timed_out") for v in usable):
        return "fail", "evidence for %s timed out" % check.get("id")
    return "fail", "evidence for %s at this revision failed" % check.get("id")


def _select_review(task, check, revision):
    records = [r for r in task.get("quality_reviews") or []
               if isinstance(r, dict) and r.get("check_id") == check.get("id")]
    usable = [r for r in records if not revision or r.get("sha") == revision]
    return records, usable


def finding_severities(findings):
    """(blocking, unknown) findings: blocker/major, and any severity outside SEVERITIES."""
    blocking, unknown = [], []
    for finding in findings or []:
        severity = finding.get("severity") if isinstance(finding, dict) else None
        if severity in BLOCKING_SEVERITIES:
            blocking.append(finding)
        elif severity not in SEVERITIES:
            unknown.append(finding)
    return blocking, unknown


def review_run_problem(record, task_id, check, run):
    """Why a review record is not backed by its registered reviewer run, or None.

    The run must exist, be a finished (exit 0) ``reviewer`` run of this
    task (so never the builder run), have declared the required skill
    ``name@version`` and have reviewed exactly the recorded SHA
    (``head_sha``, from ``run register --head``). This is attestation-level:
    it catches wrong or hand-edited records, not a forged registry.
    """
    rid = record.get("run_id")
    if not rid:
        return "has no run_id; a finished reviewer run is required as evidence of the review"
    if not isinstance(run, dict):
        return "run_id %s is not a registered run" % rid
    problems = []
    if run.get("role") != "reviewer":
        problems.append("run %s has role %s, not reviewer (a builder run cannot review)"
                        % (rid, run.get("role")))
    if run.get("task") != task_id:
        problems.append("run %s belongs to task %s, not %s" % (rid, run.get("task"), task_id))
    if run.get("status") != "exited" or run.get("exit_code") != 0:
        problems.append("run %s is %s with exit_code %s, not finished with exit 0"
                        % (rid, run.get("status"), run.get("exit_code")))
    skill = check.get("skill")
    if skill and skill not in (run.get("skills_declared") or []):
        problems.append("run %s did not declare the required skill %s" % (rid, skill))
    if run.get("head_sha") != record.get("sha"):
        problems.append("run %s reviewed head %s, not %s (register reviewer runs with --head)"
                        % (rid, run.get("head_sha"), record.get("sha")))
    return "; ".join(problems) or None


def review_run_ids(graph):
    """{run_id: number of review records in the whole graph that cite it}."""
    counts = {}
    for task in (graph.get("tasks") or []) if isinstance(graph, dict) else []:
        for review in (task.get("quality_reviews") or []) if isinstance(task, dict) else []:
            if isinstance(review, dict) and review.get("run_id"):
                counts[review["run_id"]] = counts.get(review["run_id"], 0) + 1
    return counts


def registry_lookup(repo):
    """run_id -> run record (or None) from the repository's run registry,
    or None when the registry module is unavailable."""
    try:
        import runs as _runs
    except ImportError:
        return None
    directory = _runs.runs_dir_for(repo, None)

    def lookup(run_id):
        try:
            return _runs.get_run(directory, run_id)
        except Exception:  # unknown, corrupt or unreadable: not evidence
            return None
    return lookup


def _review_evidence(task, check, revision, current_hash, sources_now=None, run_check=None):
    """(state, reason) for a review check. Declared/attempted != completed pass.

    ``run_check(record)`` returns why the record is not backed by its
    registered reviewer run (None when it is); without it no review passes.
    """
    records, usable = _select_review(task, check, revision)
    if not records:
        return "missing", ("no completed review recorded for %s (skill %s); "
                           "a declared or attempted review is not a pass"
                           % (check.get("id"), check.get("skill")))
    if revision and not usable:
        return "stale", ("review for %s is at old revision(s) %s, not %s"
                         % (check.get("id"),
                            ", ".join(sorted({str(r.get("sha")) for r in records})), revision))
    record = usable[-1]
    if record.get("status") == "timeout":
        return "fail", "review for %s timed out; treated as not passed" % check.get("id")
    if record.get("status") not in (None, "completed"):
        return "fail", "review for %s ended with status %s" % (check.get("id"), record.get("status"))
    if record.get("verdict") != "pass":
        return "fail", "review for %s failed" % check.get("id")
    if check.get("skill") and record.get("skill") != check.get("skill"):
        return "stale", ("review for %s used skill %r, not required %r (stale skill version)"
                         % (check.get("id"), record.get("skill"), check.get("skill")))
    if current_hash and record.get("policy_sha256") != current_hash:
        return "stale", ("review for %s is not bound to the current policy hash %s"
                         % (check.get("id"), current_hash))
    if sources_now is not None and record.get("sources") != sources_now:
        return "stale", ("review for %s is not bound to the current requirement/decision "
                         "sources (a source changed or the binding is missing)" % check.get("id"))
    blocking, unknown = finding_severities(record.get("findings"))
    if unknown:
        return "fail", ("review for %s is malformed: finding severity must be one of %s"
                        % (check.get("id"), ", ".join(SEVERITIES)))
    if blocking:
        return "fail", ("review for %s passed but carries %d blocker/major finding(s); "
                        "a pass verdict with blocking findings is not a pass"
                        % (check.get("id"), len(blocking)))
    ok, missing_crit = _criteria_covered(check.get("criteria"), record.get("criteria"))
    if not ok:
        return "stale", ("review for %s does not cover criteria %s"
                         % (check.get("id"), ", ".join(missing_crit)))
    problem = (run_check(record) if run_check is not None
               else "cannot be checked against a run registry")
    if problem:
        return "untrusted", "review for %s %s" % (check.get("id"), problem)
    return "pass", ""


def _lower(value):
    return value.lower() if isinstance(value, str) else value


def _is_ancestor(repo, older, newer):
    """True when full SHA ``older`` is an ancestor of (or equal to) full SHA ``newer``."""
    if not repo or not isinstance(older, str) or not isinstance(newer, str):
        return False
    if not (_SHA_RE.match(older) and _SHA_RE.match(newer)):
        return False
    return _git_text(repo, ["merge-base", "--is-ancestor", older, newer]) is not None


def shared_records(graph):
    """The graph's object-shaped candidate_verifications entries (others are validation errors)."""
    entries = graph.get("candidate_verifications") if isinstance(graph, dict) else None
    if not isinstance(entries, list):
        return []
    return [r for r in entries if isinstance(r, dict)]


def _record_context(record):
    context = record.get("context")
    return context if isinstance(context, dict) else {}


def _record_covers(record):
    covers = _record_context(record).get("covers")
    return covers if isinstance(covers, dict) else {}


def _containment_problems(context, task, repo):
    """Why the task is no longer the tip the candidate verified (DESIGN section 5.6)."""
    tid = task.get("id")
    expected = context.get("expected") if isinstance(context.get("expected"), list) else []
    row = next((r for r in expected if isinstance(r, list) and len(r) == 3 and r[0] == tid),
               None)
    if row is None:
        return ["task %s is not in the candidate's expected set" % tid]
    landed = task.get("landed") if isinstance(task.get("landed"), dict) else {}
    review_record = task.get("review") if isinstance(task.get("review"), dict) else {}
    tip = landed.get("tip_sha") or task.get("tip_sha")
    review = review_record.get("sha")
    if (_lower(tip), _lower(review)) != (_lower(row[1]), _lower(row[2])):
        return ["task %s changed since the candidate was verified (verified tip %s, review %s; "
                "now tip %s, review %s)" % (tid, row[1], row[2] or "none", tip or "none",
                                            review or "none")]
    candidate = context.get("candidate_sha")
    if not repo:
        return ["containment of task %s cannot be checked without a repository" % tid]
    if not _is_ancestor(repo, tip, candidate):
        return ["task %s tip %s is not contained in candidate %s" % (tid, tip, candidate)]
    if review and not _is_ancestor(repo, review, candidate):
        return ["task %s reviewed SHA %s is not contained in candidate %s"
                % (tid, review, candidate)]
    return []


def _shared_problems(record, task, check, revision, repo, current_hash, sources_now):
    """Every reason shared ``record`` cannot serve ``task`` at ``revision``.

    An empty list means usable (DESIGN section 6). ``check`` is the
    effective check object, or None for a free-argv record (only the
    check-independent conditions apply then).
    """
    context = _record_context(record)
    tid = task.get("id")
    problems = []
    if record.get("kind") != "cli-run":
        problems.append("is not a cli-run record")
    if _lower(record.get("revision")) != _lower(revision):
        problems.append("ran at candidate %s, not %s" % (record.get("revision"), revision))
    if context.get("policy_sha256") != current_hash:
        problems.append("policy changed since the run (its hash is not the current policy hash)")
    if context.get("sources") != sources_now:
        problems.append("requirement/decision sources changed since the run")
    if context.get("platform") != platform_id():
        problems.append("ran on platform %s, not %s" % (context.get("platform"), platform_id()))
    problems.extend(_containment_problems(context, task, repo))
    if check is None:
        return problems
    if context.get("check_sha256") != check_sha256(check):
        problems.append("check definition changed since the run")
    if context.get("argv") != check.get("command"):
        problems.append("argv differs from the check command")
    allowed = ([check["runner"]] if check.get("runner") else []) + list(check.get("runners") or [])
    if allowed and context.get("runner") not in allowed:
        problems.append("ran with runner %s; the check requires %s"
                        % (context.get("runner"), ", ".join(allowed)))
    if record.get("result") == "pass":
        problem = enforcer.enforcer_problem(check, record)
        if problem:
            problems.append(problem)
    covered = set(_record_covers(record).get(tid) or [])
    missing = sorted(set(check.get("criteria") or []) - covered)
    if missing:
        problems.append("does not cover criteria %s" % ", ".join(missing))
    return problems


def _strict_shared_result(record, check):
    """Keep inconsistent strict evidence visible as a failure instead of
    silently falling back to an older pass. Context checks still apply."""
    if record.get("result") == "pass" and ((check or {}).get("result") or {}).get("require_pass"):
        problem = enforcer.enforcer_problem(check, record)
        if problem:
            return dict(record, result="fail", failure_reason=problem)
    return record


def _shared_view(record, task, revision):
    """A cli-run-shaped record for one covered task, for _command_evidence."""
    context = _record_context(record)
    return {"check_id": record.get("check_id"), "kind": "cli-run",
            "result": record.get("result"), "revision": revision,
            "timed_out": bool(record.get("timed_out")), "argv": context.get("argv"),
            "policy_sha256": context.get("policy_sha256"), "sources": context.get("sources"),
            "exit_code": record.get("exit_code"),
            "criteria": list(_record_covers(record).get(task.get("id")) or []),
            "output_sha256": record.get("output_sha256"),
            "invocation_id": record.get("invocation_id"),
            "enforcer": record.get("enforcer"), "shared_id": record.get("id")}


def _shared_failure(record):
    covers = ", ".join(sorted(_record_covers(record)))
    if record.get("timed_out"):
        what = "timed out at candidate %s" % record.get("revision")
    else:
        what = "failed at candidate %s (exit %s)" % (record.get("revision"), record.get("exit_code"))
    detail = ": %s" % record["failure_reason"] if record.get("failure_reason") else ""
    return "shared run %s %s%s; covers %s" % (record.get("id"), what, detail, covers)


def shared_views(graph, task, check, revision, repo, current_hash, sources_now):
    """Shared candidate evidence usable by one task for one check at ``revision``.

    Returns ``(views, reasons)``. ``views`` are cli-run-shaped records
    (``criteria`` = the task's covers, ``shared_id`` = cv-N) that
    _command_evidence reads like task records. A failed shared run that
    matches the context is a view too, so every covered task shows it.
    ``reasons`` has one entry per failed condition of every shared record
    that names this check and this task but does not apply now, plus the
    failure line of each matching failed run. Only candidate-stage command
    checks have shared evidence; task-stage evidence stays per task.
    """
    if check.get("kind") != "command" or check.get("stage") != "candidate" or not revision:
        return [], []
    tid = task.get("id")
    views, reasons = [], []
    for record in shared_records(graph):
        if record.get("check_id") != check.get("id") or tid not in _record_covers(record):
            continue
        record = _strict_shared_result(record, check)
        problems = _shared_problems(record, task, check, revision, repo, current_hash,
                                    sources_now)
        if problems:
            reasons.extend("shared run %s: %s" % (record.get("id"), problem)
                           for problem in problems)
            continue
        views.append(_shared_view(record, task, revision))
        if record.get("result") != "pass":
            reasons.append(_shared_failure(record))
    return views, reasons


def shared_pass_criteria(graph, task, revision, repo):
    """Criteria ``task`` holds from usable shared passes at ``revision`` (DESIGN section 7).

    A shared record counts when it passed, covers the task and satisfies
    every condition of section 6 (for a free-argv record, the
    check-independent ones; for a check record, its candidate-stage
    command check must still exist). Failed, timed-out or stale records
    add nothing. Empty when there are no shared records, so graphs
    without the field keep their coverage exactly.
    """
    records = shared_records(graph)
    tid = task.get("id")
    if not records or not revision or not repo or not tid:
        return set()
    resolved = resolve_policy(repo)
    policy = resolved.get("policy")
    current_hash = resolved.get("hash")
    sources_now = source_hashes(repo, policy, revision) if policy else None
    checks = {c.get("id"): c for c in effective_checks(graph, policy, task)}
    covered, seen = set(), set()
    for record in reversed(records):
        if tid not in _record_covers(record) or record.get("check_id") in seen:
            continue
        check = None
        if record.get("check_id") is not None:
            check = checks.get(record.get("check_id"))
            if check is None or check.get("kind") != "command" \
                    or check.get("stage") != "candidate":
                continue
        record = _strict_shared_result(record, check)
        if _shared_problems(record, task, check, revision, repo, current_hash, sources_now):
            continue
        seen.add(record.get("check_id"))
        if record.get("result") == "pass" and not record.get("timed_out"):
            covered.update(_record_covers(record).get(tid) or [])
    return covered


def _evidence_label(state, views):
    """``cv-N`` when a shared run decided the state, else ``task``."""
    if state == "pass":
        decider = next((v for v in views if v["result"] == "pass"), None)
    elif state == "fail":
        decider = next((v for v in views if v["result"] != "pass"), None)
    else:
        decider = None
    return decider["shared_id"] if decider else "task"


def _advisory_findings(findings):
    return [f for f in findings or []
            if isinstance(f, dict) and f.get("severity") in SEVERITIES
            and f.get("severity") not in BLOCKING_SEVERITIES]


def readiness_blockers(policy, task, repo, ci=False):
    problems = []
    if not ci and task_authorized_scope(policy, task) == "tests" and not (
            ((policy or {}).get("authorization") or {}).get("test_paths")):
        problems.append({"task": task.get("id"), "check": None, "kind": "policy",
                         "reason": "tests-only authorization requires authorization.test_paths"})
    if (policy or {}).get("readiness"):
        import readiness
        problems.extend(readiness.blockers(policy, task, repo, ci))
    return problems


def _failure_class(check, task, revision, views):
    """Classify recorded outcomes, never guess from command output text."""
    if check["kind"] == "review":
        _, reviews = _select_review(task, check, revision)
        if reviews and reviews[-1].get("status") in ("timeout", "error"):
            return "infrastructure"
        return "review"
    records = views or [v for v in task.get("verifications") or []
                        if v.get("check_id") == check["id"] and v.get("revision") == revision]
    last = records[-1] if records else {}
    assessment = last.get("enforcer") if isinstance(last.get("enforcer"), dict) else {}
    if (last.get("timed_out") or assessment.get("outcome") in ("missing", "invalid")
            or assessment.get("exit_outcome") in ("missing", "invalid")):
        return "infrastructure"
    return "integration" if check["stage"] == "candidate" else "code"


def review_priority(graph, task, blockers):
    """Transparent human triage. No priority can satisfy or weaken a gate."""
    failures = sum(v.get("result") == "fail" for v in task.get("verifications") or [])
    failures += sum(r.get("result") == "fail" and task["id"] in _record_covers(r)
                    for r in shared_records(graph))
    repairs = len((task.get("repair") or {}).get("attempts") or [])
    rounds = task.get("review_rounds")
    rounds = rounds if isinstance(rounds, int) else 0
    signals = {"failed_checks": sum(b.get("state") == "fail" for b in blockers),
               "failed_verifications": failures, "repairs": repairs, "review_rounds": rounds}
    score = 3 * signals["failed_checks"] + failures + 2 * repairs + rounds
    return {"score": score, "signals": signals,
            "priority": "high" if score >= 3 else "normal" if score else "low"}


def check_paths(repo, task, revision):
    """Use the same path selection for shared recording and gating."""
    changed = None
    head = check_revision_head(task, revision)
    if repo and task.get("base_sha") and head:
        # Select from the task's own diff plus the evaluated revision's: a
        # candidate that does not (yet) contain the task still selects its checks.
        own = check_revision_head(task, None)
        diffs = [diff_files(repo, task.get("base_sha"), rev)
                 for rev in dict.fromkeys(r for r in (own, head) if r)]
        changed = (DIFF_UNREADABLE if any(d is None for d in diffs)
                   else sorted(set().union(*diffs)))
    return changed


def evaluate_checks(graph, policy, resolved, task, revision=None, stage=None, repo=None,
                    sources_now=None, run_lookup=None):
    """Evaluate applicable checks for one task.

    Returns {"blockers": [...], "advisory": [...], "satisfied": [ids]}.
    Mandatory non-pass evidence blocks; advisory non-pass stays visible.
    ``revision`` None means: task stage at reviewed/tip SHA, candidate
    stage at the graph candidate (or tip). With a repo, glob selection
    uses the task's actual diff; command evidence is bound to the policy
    sources at the revision it tested, review evidence to the sources at
    HEAD (where record-review binds them). Review records are re-verified against the run
    registry (``run_lookup``, default: the repo's registry) so a
    hand-edited review never passes.
    """
    blockers, advisory, satisfied = [], [], []
    if run_lookup is None and repo:
        run_lookup = registry_lookup(repo)
    blockers.extend(readiness_blockers(policy, task, repo))
    run_uses = review_run_ids(graph)
    current_hash = resolved.get("hash") if resolved else None
    if resolved and resolved.get("state") == "invalid":
        blockers.append({"task": task.get("id"), "check": None, "kind": "policy",
                         "reason": "invalid policy: %s" % "; ".join(resolved.get("errors") or [])})
    review_sha = ((task.get("review") or {}).get("sha") or task.get("tip_sha"))
    sources_cache = {}

    def sources_at(rev):
        """Source hashes bound at ``rev``. An explicit ``sources_now`` wins.

        Command evidence (run-verification) binds the sources of the
        revision it tested; review evidence (record-review) binds HEAD.
        """
        if sources_now is not None:
            return sources_now
        if not repo:
            return None
        key = rev or "HEAD"
        if key not in sources_cache:
            sources_cache[key] = source_hashes(repo, policy, key)
        return sources_cache[key]
    head = check_revision_head(task, revision)
    changed = check_paths(repo, task, revision)
    for check in applicable_checks(graph, policy, task, stage=stage, changed=changed):
        if check.get("stage") == "candidate":
            check_revision = revision or graph.get("candidate_sha") or review_sha
        else:
            check_revision = revision or review_sha
        evidence, shared_reasons = "task", []
        if check.get("kind") == "command":
            check_sources = sources_at(check_revision)
            views, shared_reasons = shared_views(graph, task, check, check_revision, repo,
                                                 current_hash, check_sources)
            # The newest usable shared verdict supersedes earlier runs for
            # this task/check. A failure cannot be hidden by a task pass.
            views = [] if check.get("required_passes", 1) > 1 else views[-1:]
            # Shared views go first: a usable pass satisfies at once, so a
            # task record that passes without covering the criteria cannot
            # stop the loop before a shared pass is seen.
            scoped = dict(task, verifications=views + list(task.get("verifications") or []))
            state, reason = _command_evidence(scoped, check, check_revision, current_hash,
                                              check_sources)
            if views and views[0]["result"] != "pass":
                state, reason = "fail", "shared candidate verification failed"
            elif not views and shared_reasons and state == "missing":
                state = "stale"
            evidence = _evidence_label(state, views)
            if state != "pass" and shared_reasons:
                reason = "; ".join([reason] + shared_reasons)
        else:
            state, reason = _review_evidence(
                task, check, check_revision, current_hash, sources_at("HEAD"),
                run_check=_run_checker(task, check, run_lookup, run_uses))
        entry = {"task": task.get("id"), "check": check.get("id"), "kind": check.get("kind"),
                 "stage": check.get("stage"), "origin": check.get("origin"),
                 "state": state, "reason": reason, "evidence": evidence,
                 "criteria": check.get("criteria") or [],
                 "skill": check.get("skill"), "revision": check_revision}
        if state == "fail":
            entry["failure_class"] = _failure_class(check, task, check_revision,
                                                     views if check["kind"] == "command" else [])
        if state == "pass":
            satisfied.append(check.get("id"))
            if check.get("kind") == "review":
                _, usable = _select_review(task, check, check_revision)
                for finding in _advisory_findings(usable[-1].get("findings") if usable else None):
                    advisory.append({"task": task.get("id"), "check": check.get("id"),
                                     "kind": "finding", "state": "advisory-finding",
                                     "reason": "%s (%s): %s" % (finding.get("id"),
                                                                finding.get("severity"),
                                                                finding.get("message")),
                                     "criteria": [finding.get("criterion")]})
        elif check.get("mandatory"):
            blockers.append(entry)
        else:
            advisory.append(entry)
    if task_authorized_scope(policy, task) == "tests" and head:
        problem = test_path_problem(repo, policy, task.get("base_sha"), head)
        if problem:
            blockers.append({"task": task.get("id"), "check": None, "kind": "diff",
                             "reason": problem})
    # Planning-only authorization: implementation files in the diff block.
    if repo and task_authorized_scope(policy, task) == "planning" \
            and (task.get("tip_sha") or (task.get("review") or {}).get("sha")):  # not started: no diff yet
        base = task.get("base_sha")
        changed_now = diff_files(repo, base, head)
        if changed_now is None:
            blockers.append({"task": task.get("id"), "check": None, "kind": "diff",
                             "reason": "planning-only task: diff cannot be read (fail closed)"})
        else:
            outside = [p for p in changed_now if not _path_matches(p, planning_paths(policy))]
            if outside:
                blockers.append({"task": task.get("id"), "check": None, "kind": "diff",
                                 "reason": ("planning-only task changed implementation files: %s"
                                            % ", ".join(outside))})
    return {"blockers": blockers, "advisory": advisory, "satisfied": satisfied}


def _run_checker(task, check, run_lookup, run_uses):
    if run_lookup is None:
        return None

    def run_check(record):
        rid = record.get("run_id")
        if rid and run_uses.get(rid, 0) > 1:
            return ("cites run %s, which backs %d review records; one reviewer run "
                    "evidences one review" % (rid, run_uses[rid]))
        return review_run_problem(record, task.get("id"), check,
                                  run_lookup(rid) if rid else None)
    return run_check


def check_revision_head(task, revision):
    if revision:
        return revision
    return (task.get("review") or {}).get("sha") or task.get("tip_sha")


def evaluate_gate(graph, policy, resolved, repo=None, candidate=None, task_id=None,
                  require_flag=False, run_lookup=None):
    """Whole-graph gate result (local mode: plan-recorded evidence)."""
    blockers, advisory, satisfied = [], [], []
    if resolved and resolved.get("state") == "invalid":
        blockers.append({"task": None, "check": None, "kind": "policy",
                         "reason": "invalid policy: %s" % "; ".join(resolved.get("errors") or [])})
    if resolved and resolved.get("state") == "absent" and policy_required(graph, resolved, require_flag):
        blockers.append({"task": None, "check": None, "kind": "policy",
                         "reason": "required project policy is missing (%s); "
                                   "a missing required policy is not 'never opted in'"
                                   % POLICY_REL_PATH})
    if not candidate and shared_records(graph):
        candidate = graph.get("candidate_sha")
    candidate = candidate or git_head(repo) or graph.get("candidate_sha")
    for task in graph.get("tasks") or []:
        if not isinstance(task, dict) or not task.get("id"):
            continue
        if task_id and task.get("id") != task_id:
            continue
        result = evaluate_checks(graph, policy, resolved, task, stage="task", repo=repo,
                                 run_lookup=run_lookup)
        # Candidate-stage evidence binds to the candidate revision.
        cand = evaluate_checks(graph, policy, resolved, task, revision=candidate,
                               stage="candidate", repo=repo, run_lookup=run_lookup)
        seen = set()
        for entry in result["blockers"] + cand["blockers"]:
            key = (entry.get("check"), entry.get("kind"), entry.get("reason"))
            if key not in seen:
                seen.add(key)
                blockers.append(entry)
        advisory.extend(result["advisory"] + cand["advisory"])
        satisfied.extend(result["satisfied"] + cand["satisfied"])
    return {"ok": not blockers, "blockers": blockers, "advisory": advisory,
            "satisfied": sorted(set(satisfied)),
            "candidate_sha": candidate,
            "policy": {"state": resolved.get("state") if resolved else "absent",
                       "hash": resolved.get("hash") if resolved else None,
                       "version": resolved.get("version") if resolved else None,
                       "source": resolved.get("source") if resolved else None}}


# ----------------------------------------------------------------------
# CI mode: nothing the change can write is trusted
# ----------------------------------------------------------------------

def ci_check_applies(check, changed):
    """CI selection from the real diff. Plan task ids are PR-controlled and
    can never narrow a check, so a ``tasks`` selector applies always."""
    applies = check.get("applies_to")
    if not isinstance(applies, dict) or not applies:
        return True
    if applies.get("tasks"):
        return True
    return any(_glob_match(path, pattern)
               for path in changed for pattern in (applies.get("globs") or []))


def evidence_listing(directory):
    """Sorted (name, sha256-of-content-or-'dir'/'unreadable') for every entry."""
    out = []
    for name in sorted(os.listdir(directory)):
        full = os.path.join(directory, name)
        try:
            if os.path.isdir(full):
                out.append((name, "dir"))
            else:
                with open(full, "rb") as handle:
                    out.append((name, hashlib.sha256(handle.read()).hexdigest()))
        except OSError:
            out.append((name, "unreadable"))
    return out


def read_review_file(path):
    """Use the same JSON checks before recording, binding and consuming evidence."""
    with open(path, "r", encoding="utf-8") as handle:
        return enforcer.parse_strict_json(handle.read())


def load_evidence_dir(directory):
    """(records, errors) from every *.json result in the evidence store."""
    records, errors = [], []
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        try:
            data = read_review_file(os.path.join(directory, name))
        except (OSError, ValueError) as exc:
            errors.append("%s: unreadable evidence (%s)" % (name, exc))
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict):
                records.append(item)
            else:
                errors.append("%s: evidence must be an object" % name)
    return records, errors


def _snapshot_status(repo):
    """Worktree status for tamper comparison, minus untracked bytecode noise.

    Parsed from NUL-separated porcelain v1 (``git status --porcelain -z``):
    each entry is XY + space + path, and a rename/copy entry is followed by
    its source path as the next field. Names are never quoted in this
    format, so a path containing " -> " cannot be misread as a rename.
    Only untracked (XY == "??") bytecode files (*.pyc / *.pyo) directly in
    a __pycache__ directory are excluded: any Python rerun may create
    those, and the rerun environment redirect (see rerun_commands) keeps
    them out of the tree anyway. Everything else stays verbatim (planted
    conftest.py or evil.py under __pycache__, a file named __pycache__,
    modified tracked .pyc, staged rename .py -> .pyc, a loose sourceless
    .pyc outside __pycache__, ...), so real tampering still trips.

    git collapses a dirty submodule to one " M sub" line, so each
    initialised submodule (nested ones included) is also snapshotted: its
    own status and HEAD, keyed by its path. Uninitialised submodules have
    no work tree to tamper with and are skipped. None when any status
    cannot be read (fail closed, as before)."""
    return _status_snapshot(repo, "", 0)


_MAX_SUBMODULE_DEPTH = 8


def _is_rerun_bytecode(path):
    parts = path.split(b"/")
    return len(parts) >= 2 and parts[-2] == b"__pycache__" \
        and parts[-1].endswith((b".pyc", b".pyo"))


def _submodule_paths(repo):
    """Gitlink paths in the index of ``repo`` (None when unreadable)."""
    try:
        proc = subprocess.run(_git_command(repo) + ["ls-files", "--stage", "-z"],
                              capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    paths = []
    for record in proc.stdout.split(b"\0"):
        meta, _, name = record.partition(b"\t")
        if meta.startswith(b"160000 ") and name:
            paths.append(name.decode("utf-8", "surrogateescape"))
    return paths


_DIGEST_LIMIT = 64 * 1024 * 1024


def _content_digest(path):
    """Marker for a dirty tracked path, never opening anything that is not a
    regular file: sha256 of a regular file's bytes (size and mtime beyond the
    size limit), "link <sha256>" for a symlink, and a type name (dir, fifo,
    socket, chardev, blockdev, other) for the rest, so a FIFO cannot block
    the snapshot. OSError when a regular file cannot be read: the caller
    treats that as an unreadable snapshot (fail closed)."""
    info = os.lstat(path)
    mode = info.st_mode
    if stat.S_ISLNK(mode):
        return "link " + hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
    if not stat.S_ISREG(mode):
        for check, name in ((stat.S_ISDIR, "dir"), (stat.S_ISFIFO, "fifo"),
                            (stat.S_ISSOCK, "socket"), (stat.S_ISCHR, "chardev"),
                            (stat.S_ISBLK, "blockdev")):
            if check(mode):
                return name
        return "other"
    if info.st_size > _DIGEST_LIMIT:
        return "large %d %d" % (info.st_size, info.st_mtime_ns)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):  # swapped since lstat
            return "other"
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest()
    finally:
        os.close(fd)


def _status_snapshot(repo, label, depth):
    try:
        proc = subprocess.run(_git_command(repo) + [
            "status", "--porcelain", "-z", "--untracked-files=all"],
            capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    fields = proc.stdout.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()  # artifact of the trailing NUL terminator
    kept = []
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if not entry:
            continue
        xy = entry[:2]
        path = entry[3:] if len(entry) > 3 and entry[2:3] == b" " else entry
        source = None
        if (b"R" in xy or b"C" in xy) and index < len(fields):
            source = fields[index]
            index += 1
        if xy == b"??" and _is_rerun_bytecode(path):
            continue
        kept.append(label + entry.decode("utf-8", "surrogateescape") + "\0")
        if xy != b"??" and b"D" not in xy:
            # status shows only " M": further edits of an already-dirty
            # file would be invisible, so bind its current content.
            try:
                digest = _content_digest(os.path.join(repo, os.fsdecode(path)))
            except OSError:
                return None  # a dirty file we cannot read: fail closed
            kept.append("content %s\0" % digest)
        if source is not None:
            kept.append(label + source.decode("utf-8", "surrogateescape") + "\0")
    submodules = _submodule_paths(repo)
    if submodules is None:
        return None
    for name in submodules:
        subdir = os.path.join(repo, name)
        if not os.path.exists(os.path.join(subdir, ".git")):
            continue  # not initialised: nothing to tamper with
        if depth >= _MAX_SUBMODULE_DEPTH:
            return None
        head = _git_text(subdir, ["rev-parse", "HEAD"])
        inner = _status_snapshot(subdir, label + name + "/", depth + 1)
        if head is None or inner is None:
            return None
        kept.append("%s%s HEAD %s\0%s" % (label, name, head.strip(), inner))
    return "".join(kept)


def _unreadable_snapshot_parts(snap, evidence_expected,
                               parts=("head", "diff", "refs", "status", "evidence")):
    """Components of a workspace snapshot that could not be read. None is a
    legitimate value only for ``evidence`` without an evidence directory;
    equal unreadable snapshots must never count as "unchanged"."""
    return [p for p in parts if snap.get(p) is None and (p != "evidence" or evidence_expected)]


def workspace_snapshot(repo, base, evidence_dir=None):
    """Everything a rerun of the change's code could tamper with, read now:
    HEAD, the diff, all refs (incl. refs/replace), the worktree status
    (untracked/dirty files such as a planted conftest.py are invisible to
    the committed diff alone; untracked bytecode noise is excluded and
    submodules are included, see _snapshot_status) and the evidence store."""
    return {"head": git_head(repo),
            "diff": diff_files(repo, base, git_head(repo)),
            "refs": _git_text(repo, ["for-each-ref", "--format=%(refname) %(objectname)"]),
            "status": _snapshot_status(repo),
            "evidence": evidence_listing(evidence_dir) if evidence_dir else None}


def bind_review_evidence(result, repo, base, head, policy, policy_sha):
    """Stamp a reviewer result with the bindings CI requires (trusted-job helper)."""
    bound = dict(result)
    bound["base_sha"] = base
    bound["head_sha"] = head
    bound["policy_sha256"] = policy_sha
    bound["sources"] = source_hashes(repo, policy, head)
    return bound


def _ci_review_problems(check, rec, ctx, run):
    """Why one evidence record is not a usable CI review (registry-backed)."""
    why = []
    if rec.get("sha") != ctx["head"]:
        why.append("reviewed sha %s is not HEAD %s" % (rec.get("sha"), ctx["head"]))
    if rec.get("base_sha") != ctx["base"]:
        why.append("base sha %s is not %s" % (rec.get("base_sha"), ctx["base"]))
    if rec.get("policy_sha256") != ctx["policy_sha"]:
        why.append("policy hash does not match the base policy")
    if check.get("skill") and rec.get("skill") != check.get("skill"):
        why.append("skill %r is not %r" % (rec.get("skill"), check.get("skill")))
    if rec.get("sources") != ctx["sources"]:
        why.append("requirement/decision sources changed or are not bound")
    if not rec.get("runner") or not rec.get("run_id"):
        why.append("runner identity or run_id missing")
        return why
    allowed = ([check["runner"]] if check.get("runner") else []) + list(check.get("runners") or [])
    if allowed and rec.get("runner") not in allowed:
        why.append("runner %r is not an allowed runner" % rec.get("runner"))
    # A bare run_id string is not evidence: the run must exist in the
    # registry and match the local record-review verification (finished
    # reviewer run that declared the skill and reviewed this SHA). CI
    # reviews are check-level, so no single task is bound here. Fail
    # closed, naming why, when the registry cannot back the run.
    if not isinstance(run, dict):
        why.append("run_id %s is not a registered run" % rec.get("run_id"))
    else:
        if run.get("role") != "reviewer":
            why.append("run %s has role %s, not reviewer" % (rec.get("run_id"), run.get("role")))
        if run.get("status") != "exited" or run.get("exit_code") != 0:
            why.append("run %s is %s with exit_code %s, not finished with exit 0"
                       % (rec.get("run_id"), run.get("status"), run.get("exit_code")))
        skill = check.get("skill")
        if skill and skill not in (run.get("skills_declared") or []):
            why.append("run %s did not declare the required skill %s" % (rec.get("run_id"), skill))
        if run.get("head_sha") != rec.get("sha"):
            why.append("run %s reviewed head %s, not %s"
                       % (rec.get("run_id"), run.get("head_sha"), rec.get("sha")))
    return why


def _ci_review_state(check, records, ctx, run_lookup=None):
    """(state, reason, advisory_findings) from the trusted evidence store only."""
    mine = [r for r in records if r.get("check_id") == check.get("id")]
    if not mine:
        return "missing", "no review evidence for %s in the trusted evidence dir" % check.get("id"), []
    passes, fails, stale = [], [], []
    uses = {}
    for rec in records:
        if isinstance(rec, dict) and rec.get("run_id"):
            uses[rec["run_id"]] = uses.get(rec["run_id"], 0) + 1
    for rec in mine:
        run = run_lookup(rec.get("run_id")) if run_lookup is not None and rec.get("run_id") else None
        why = _ci_review_problems(check, rec, ctx, run)
        if rec.get("run_id") and uses.get(rec["run_id"], 0) > 1:
            why.append("cites run %s, which backs %d review records; one reviewer run "
                       "evidences one review" % (rec["run_id"], uses[rec["run_id"]]))
        ok, missing = _criteria_covered(check.get("criteria"), rec.get("criteria"))
        if not ok:
            why.append("does not cover criteria %s" % ", ".join(missing))
        if why:
            stale.append("; ".join(why))
            continue
        blocking, unknown = finding_severities(rec.get("findings"))
        if rec.get("status", "completed") != "completed" or rec.get("verdict") != "pass" \
                or blocking or unknown:
            fails.append(rec)
        else:
            passes.append(rec)
    if fails:
        return "fail", ("review for %s failed, carries blocker/major findings or has a "
                        "finding severity outside %s" % (check.get("id"), ", ".join(SEVERITIES))), []
    if passes:
        return "pass", "", _advisory_findings(passes[-1].get("findings"))
    return "stale", "review evidence for %s is stale: %s" % (check.get("id"), stale[-1]), []


def protected_paths(policy):
    paths = (policy or {}).get("protected_paths")
    return list(paths) if _str_list(paths) else []


def evaluate_ci_gate(graph, base_res, head_res, repo, base, head, evidence_dir=None,
                     require_flag=False, task_id=None, rerun_fn=None, rerun_mode="both",
                     base_graph=None, run_lookup=None):
    """CI gate. Trusts only the base policy, the real diff base..head, commands it
    reruns itself and review evidence from a store the change cannot write.
    The change's plan (tasks, recorded evidence, authorized_scope) is never
    trusted: task-specific authorization comes from ``base_graph``, the plan
    as committed at the base (None: the policy's default scope only).

    ``rerun_mode``: ``both`` (reruns, weaker: the change's code runs in the
    same process that reads evidence), ``none`` (never executes the change's
    code; command checks are left to a rerun-only job) or ``only`` (only
    reruns commands; reads no evidence)."""
    blockers, advisory, satisfied, rerun_results = [], [], [], []
    policy = base_res.get("policy") if base_res else None
    if run_lookup is None and repo:
        try:
            run_lookup = registry_lookup(repo)
        except Exception:  # no usable registry here: reviews fail closed below
            run_lookup = None
    gate = {"mode": "ci", "candidate_sha": head, "base_sha": base,
            "rerun_mode": rerun_mode,
            "policy": {"state": base_res.get("state") if base_res else "absent",
                       "hash": base_res.get("hash") if base_res else None,
                       "version": base_res.get("version") if base_res else None,
                       "source": base_res.get("source") if base_res else None}}

    use_evidence = rerun_mode != "only"
    snap = workspace_snapshot(repo, base, evidence_dir if use_evidence else None)
    records, ev_errors = [], []
    if use_evidence and evidence_dir:
        records, ev_errors = load_evidence_dir(evidence_dir)
    policy_sources = source_hashes(repo, policy, head) if policy else None

    def block(kind, reason, check=None, **extra):
        entry = {"task": None, "check": check, "kind": kind, "reason": reason}
        entry.update(extra)
        blockers.append(entry)

    if task_id is not None:
        # The CI gate is whole-graph; a --task filter must never be silently
        # ignored here (the CLI rejects it as a usage error in CI mode).
        block("policy", "--task %s is not supported in CI mode: the CI gate evaluates "
             "the whole graph, not one task" % (task_id,))
    if base_res.get("state") == "invalid":
        block("policy", "invalid policy at trusted base: %s" % "; ".join(base_res.get("errors") or []))
    if base_res.get("state") == "absent":
        if require_flag:
            block("policy", "required project policy is missing at trusted base %s" % base)
    if policy is not None:
        if head_res.get("state") == "invalid":
            block("policy", "invalid policy at head: %s" % "; ".join(head_res.get("errors") or []))
        elif head_res.get("state") == "absent":
            block("policy", "policy present at trusted base %s but missing at head" % base)
        elif head_res.get("policy") is not None:
            blockers.extend(weakening_blockers(policy, head_res["policy"]))
    if policy is None:
        gate.update(ok=not blockers, blockers=blockers, advisory=advisory, satisfied=[], rerun=[])
        return gate
    for part in _unreadable_snapshot_parts(snap, bool(use_evidence and evidence_dir),
                                           ("refs", "status", "evidence")):
        block("tamper", "workspace snapshot component %s is unreadable before the rerun "
              "(fail closed)" % part)
    changed = snap["diff"]
    if snap["head"] != head:
        block("diff", "HEAD %s is not the gate's HEAD %s" % (snap["head"], head))
    if changed is None:
        block("diff", "diff %s..%s cannot be read (fail closed)" % (base, head))
        changed = []
    policy_sha = base_res.get("hash")
    selected = [c for c in policy.get("checks") or [] if ci_check_applies(c, changed)]
    # Authorization: the broadest scope any task of the BASE plan could hold
    # under the policy ceiling (plan scopes are ignored), or the default
    # scope without a base plan. Tasks the change adds to its own plan
    # never widen it.
    plan_tasks = [t for t in graph.get("tasks") or [] if isinstance(t, dict) and t.get("id")]
    base_tasks = [t for t in ((base_graph or {}).get("tasks") or [])
                  if isinstance(t, dict) and t.get("id")]
    # The change cannot select readiness tasks or provide authorization.
    # An unscoped diff must satisfy every protected scope, even without a plan.
    if policy.get("readiness") and use_evidence:
        trusted = {t["id"]: t for t in base_tasks}
        for tid in sorted({tid for r in policy["readiness"] for tid in r["tasks"]}):
            if tid not in trusted:
                # A fabricated {"id": tid} task has no requirements/cases of
                # its own and would vacuously satisfy readiness coverage.
                block("readiness", "readiness task %s is not in the trusted base plan "
                     "(fail closed)" % (tid,), task=tid)
                continue
            blockers.extend(readiness_blockers(policy, trusted[tid], repo, ci=True))
    scopes = [policy_authorized_scope(policy, t) for t in base_tasks] \
        or [policy_authorized_scope(policy, {})]
    auth = policy.get("authorization") or {}
    if auth.get("default_scope") == "tests" or "tests" in (auth.get("tasks") or {}).values():
        # A combined diff cannot attribute production edits to individual tasks.
        # Neither an incomplete base plan nor a changed plan can narrow the guard.
        problem = test_path_problem(repo, policy, base, head)
        if problem:
            block("diff", problem)
            gate.update(ok=False, blockers=blockers, advisory=advisory, satisfied=[], rerun=[])
            return gate
    # Any planning-scoped base task constrains the whole (unattributable)
    # combined diff, not only graphs where every task is planning-scoped.
    if "planning" in scopes:
        outside = [p for p in changed if not _path_matches(p, planning_paths(policy))]
        if outside:
            block("diff", "planning-only authorization: changed implementation files: %s"
                  % ", ".join(outside))
    for check in selected:
        if check.get("kind") == "review" and check.get("mandatory") \
                and not (check.get("runner") or check.get("runners")):
            block("policy", "mandatory review %s names no runner/runners allowlist; CI cannot "
                  "tell which reviewer identity is trusted" % check.get("id"), check=check.get("id"))
    commands = [c for c in selected if c.get("kind") == "command"]
    for check in commands:
        if not check.get("mandatory"):
            advisory.append({"task": None, "check": check.get("id"), "kind": "command",
                             "state": "not-run", "reason": "advisory command not rerun by CI"})
    if rerun_mode == "none":
        for check in commands:
            if check.get("mandatory"):
                advisory.append({"task": None, "check": check.get("id"), "kind": "command",
                                 "state": "delegated",
                                 "reason": "not rerun here (--no-rerun); the --rerun-only job must pass"})
        rerun_results = []
    else:
        run = rerun_fn or rerun_commands
        rerun_results = run(repo, commands)
        after = workspace_snapshot(repo, base, evidence_dir if use_evidence else None)
        for part in _unreadable_snapshot_parts(after, bool(use_evidence and evidence_dir)):
            block("tamper", "workspace snapshot component %s is unreadable after the rerun "
                  "(fail closed)" % part)
        if after != snap:
            changed_parts = [k for k in snap if snap[k] != after[k]]
            block("tamper", "workspace or evidence changed during rerun (%s); the change's code "
                  "must not run where evidence can be written" % ", ".join(changed_parts))
    if rerun_mode != "none":
        expected = {c["id"]: c for c in commands if c["mandatory"]}
        receipts = {}
        if not isinstance(rerun_results, list):
            block("command", "expected a list of command results")
            rerun_results = []
        for row in rerun_results:
            cid = row.get("check") if isinstance(row, dict) else None
            if not isinstance(cid, str) or cid not in expected:
                block("command", "unexpected command result")
                continue
            receipts.setdefault(cid, []).append(row)
        for cid, check in expected.items():
            rows = receipts.get(cid, [])
            count = check.get("required_passes", 1)
            ids = [row.get("run_id") for row in rows]
            if len(rows) != count or (count > 1 and
                    (any(not isinstance(rid, str) or not rid for rid in ids) or len(set(ids)) != count)):
                block("command", "expected %d independent reruns for %s, got %d" % (count, cid, len(rows)), check=cid)
                continue
            problems = []
            for rr in rows:
                if (rr.get("result") != "pass" or rr.get("timed_out") is not False
                        or enforcer.map_exit(check.get("result"), rr.get("exit_code")) != "pass"):
                    problems.append("rerun %s failed (exit %s, timed_out %s)" %
                                    (cid, rr.get("exit_code"), rr.get("timed_out")))
                else:
                    problem = enforcer.enforcer_problem(check, dict(rr, revision=head))
                    if problem:
                        problems.append(problem)
            for problem in problems:
                block("command", problem, check=cid)
            if not problems:
                satisfied.append(cid)
    reviews = [c for c in selected if c.get("kind") == "review"]
    if rerun_mode == "only":
        for check in reviews:
            advisory.append({"task": None, "check": check.get("id"), "kind": "review",
                             "state": "delegated",
                             "reason": "not evaluated here (--rerun-only); the evidence job must pass"})
        reviews = []
    for err in ev_errors:
        advisory.append({"task": None, "check": None, "kind": "evidence", "state": "ignored",
                         "reason": err})
    ctx = {"head": head, "base": base, "policy_sha": policy_sha,
           "sources": policy_sources}
    review_states = {}
    for check in reviews:
        review_states[check.get("id")] = _ci_review_state(check, records, ctx, run_lookup=run_lookup)
    # Protected paths (tests, shadowable modules): the reruns execute the
    # change's own code, so touching them needs a passing mandatory review
    # whose applies_to covers the path. A tasks-only selector applies to
    # its tasks in CI selection but covers no path, so it must not satisfy
    # protected-path coverage; only an absent selector or globs matching
    # the path cover it.
    for path in [p for p in changed if _path_matches(p, protected_paths(policy))]:
        def _covers_protected(check, path=path):
            applies = check.get("applies_to")
            if not isinstance(applies, dict) or not applies:
                return True
            return any(_glob_match(path, pattern) for pattern in applies.get("globs") or [])
        covering = [c for c in policy.get("checks") or [] if c.get("kind") == "review"
                    and c.get("mandatory") and _covers_protected(c)]
        if rerun_mode == "only":
            advisory.append({"task": None, "check": None, "kind": "protected", "state": "delegated",
                             "reason": "%s is a protected path; the evidence job decides" % path})
        elif not any(review_states.get(c.get("id"), ("missing",))[0] == "pass" for c in covering):
            block("protected", "change touches protected path %s; it needs a passing mandatory "
                  "review whose applies_to covers it (%s)"
                  % (path, ", ".join(c.get("id") for c in covering)
                     or "no mandatory review covers it"))
    for check in reviews:
        state, reason, findings = review_states[check.get("id")]
        if state == "missing":
            planned = [t.get("id") for t in plan_tasks
                       if any(isinstance(r, dict) and r.get("check_id") == check.get("id")
                              for r in t.get("quality_reviews") or [])]
            if planned:
                reason += " (untrusted (plan-recorded) review exists in %s; it does not count)" \
                          % ", ".join(planned)
        entry = {"task": None, "check": check.get("id"), "kind": "review", "state": state,
                 "reason": reason, "stage": check.get("stage"), "skill": check.get("skill"),
                 "criteria": check.get("criteria") or [], "revision": head}
        if state == "pass":
            satisfied.append(check.get("id"))
            for f in findings:
                advisory.append({"task": None, "check": check.get("id"), "kind": "finding",
                                 "state": "advisory-finding",
                                 "reason": "%s (%s): %s" % (f.get("id"), f.get("severity"),
                                                            f.get("message"))})
        elif check.get("mandatory"):
            blockers.append(entry)
        else:
            advisory.append(entry)
    gate.update(ok=not blockers, blockers=blockers, advisory=advisory,
                satisfied=sorted(set(satisfied)), rerun=rerun_results)
    return gate


def weakening_blockers(base_policy, head_policy):
    """Blockers when the head policy weakens anything the trusted base requires."""
    blockers = []
    if not isinstance(base_policy, dict):
        return blockers
    head_policy = head_policy or {}

    def weak(check, reason, kind="policy"):
        blockers.append({"task": None, "check": check, "kind": kind,
                         "reason": "policy weakening: %s relative to the trusted base policy" % reason})

    head_by_id = {c.get("id"): c for c in head_policy.get("checks") or []
                  if isinstance(c, dict)}
    for check in base_policy.get("checks") or []:
        if not isinstance(check, dict) or not check.get("mandatory"):
            continue
        cid = check.get("id")
        head = head_by_id.get(cid)
        if head is None:
            weak(cid, "mandatory check %s removed" % cid)
            continue
        if not head.get("mandatory"):
            weak(cid, "mandatory check %s downgraded to advisory" % cid)
        for field in ("kind", "stage", "command", "skill", "runner", "runners", "applies_to", "result"):
            if head.get(field) != check.get(field):
                weak(cid, "mandatory check %s changed its %s" % (cid, field))
        if head.get("required_passes", 1) < check.get("required_passes", 1):
            weak(cid, "mandatory check %s requires fewer passes" % cid)
        if not set(check.get("criteria") or []).issubset(set(head.get("criteria") or [])):
            weak(cid, "mandatory check %s covers fewer criteria" % cid)
    if base_policy.get("required") and not head_policy.get("required"):
        weak(None, "policy.required was turned off")
    for rule in base_policy.get("readiness", []):
        if rule not in head_policy.get("readiness", []):
            weak(None, "readiness rule %s removed or changed" % rule["id"])
    base_auth = base_policy.get("authorization") or {}
    head_auth = head_policy.get("authorization") or {}
    if _scope_rank(head_auth.get("default_scope", "implementation")) \
            > _scope_rank(base_auth.get("default_scope", "implementation")):
        weak(None, "authorization.default_scope was widened")
    base_tasks, head_tasks = base_auth.get("tasks") or {}, head_auth.get("tasks") or {}
    for tid in sorted(set(base_tasks) | set(head_tasks)):
        scope = base_tasks.get(tid, base_auth.get("default_scope", "implementation"))
        if _scope_rank(head_tasks.get(tid, head_auth.get("default_scope", "implementation"))) \
                > _scope_rank(scope):
            weak(None, "authorization for task %s was widened" % tid)
    if base_auth.get("test_paths") and (not head_auth.get("test_paths") or
            not set(head_auth["test_paths"]).issubset(base_auth["test_paths"])):
        weak(None, "authorization.test_paths was removed or widened")
    if planning_paths(head_policy) != planning_paths(base_policy):
        weak(None, "authorization.planning_paths was changed")
    dropped = sorted(set(protected_paths(base_policy)) - set(protected_paths(head_policy)))
    if dropped:
        weak(None, "protected_paths dropped %s" % ", ".join(dropped))
    if source_paths(base_policy) and not set(source_paths(base_policy)).issubset(
            set(source_paths(head_policy))):
        weak(None, "policy.sources dropped a source document")
    return blockers


_PYTHON_NAME_RE = re.compile(r"^(python|pypy)[0-9.]*(d|m|t)?(\.exe)?$")
# Wrappers that exec their argument vector; option letters that take a
# separate value are listed so the value is not mistaken for the command.
_EXEC_WRAPPERS = {"nice": "n", "nohup": "", "command": "", "exec": "a", "time": "fo",
                  "timeout": "sk", "stdbuf": "ioe", "setsid": "", "ionice": "cnpPu"}
# GNU long options per wrapper: name -> takes a separate value. getopt_long
# accepts any unambiguous prefix, so scans resolve abbreviations against these.
_WRAPPER_LONG = {
    "timeout": {"--foreground": 0, "--kill-after": 1, "--preserve-status": 0,
                "--signal": 1, "--verbose": 0, "--help": 0, "--version": 0},
    "nice": {"--adjustment": 1, "--help": 0, "--version": 0},
    "stdbuf": {"--input": 1, "--output": 1, "--error": 1, "--help": 0, "--version": 0},
    "time": {"--format": 1, "--output": 1, "--append": 0, "--portability": 0,
             "--verbose": 0, "--quiet": 0, "--help": 0, "--version": 0},
    "ionice": {"--class": 1, "--classdata": 1, "--ignore": 0, "--pid": 1, "--pgid": 1,
               "--uid": 1, "--notrunc": 0, "--help": 0, "--version": 0},
}
_ENV_LONG = {"--ignore-environment": 0, "--unset": 1, "--chdir": 1, "--split-string": 1,
             "--argv0": 1, "--null": 0, "--debug": 0, "--default-signal": 0,
             "--ignore-signal": 0, "--block-signal": 0, "--list-signal-handling": 0,
             "--help": 0, "--version": 0}


def _resolve_long(name, table):
    """Full option for ``name`` (``--sig`` for --signal), None when it is
    unknown or ambiguous."""
    if name in table:
        return name
    matches = [opt for opt in table if opt.startswith(name)]
    return matches[0] if len(matches) == 1 else None
_PYTHON_VALUE_SHORT = "cmWXQ"  # -c/-m end the options; -W/-X/-Q take a value
_CACHE_ENV_NAMES = ("PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE")


def _env_wrapper_scan(args):
    """(strips, fatal, index) for ``env`` arguments: ``strips`` names how the
    environment is dropped or overridden (None when untouched), ``fatal`` a
    form that cannot be analysed, ``index`` where the wrapped command starts."""
    strips = None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            index += 1
            break
        if arg.startswith("--"):
            name = (_resolve_long(arg.split("=", 1)[0], _ENV_LONG) or "")[2:]
            if name == "ignore-environment":
                strips = strips or "env --ignore-environment"
            elif name == "unset":
                value = arg.split("=", 1)[1] if "=" in arg else (
                    args[index + 1] if index + 1 < len(args) else "")
                if value in _CACHE_ENV_NAMES:
                    strips = strips or "env --unset %s" % value
                index += 1 if "=" in arg else 2
                continue
            elif name == "split-string":
                return strips, "env --split-string (not analysed)", index
            elif name in ("chdir", "argv0") and "=" not in arg:
                index += 2
                continue
            index += 1
            continue
        if arg == "-":  # the old spelling of --ignore-environment
            strips = strips or "env -"
            index += 1
            continue
        if arg.startswith("-") and len(arg) > 1:
            letters = arg[1:]
            for pos, ch in enumerate(letters):
                if ch == "i":
                    strips = strips or "env -i"
                elif ch == "S":
                    return strips, "env -S (not analysed)", index
                elif ch in "uCaP":
                    value = letters[pos + 1:] or (
                        args[index + 1] if index + 1 < len(args) else "")
                    if ch == "u" and value in _CACHE_ENV_NAMES:
                        strips = strips or "env -u %s" % value
                    if not letters[pos + 1:]:
                        index += 1
                    break
            index += 1
            continue
        if "=" in arg:
            if arg.split("=", 1)[0] in _CACHE_ENV_NAMES:
                strips = strips or "env %s=..." % arg.split("=", 1)[0]
            index += 1
            continue
        break
    return strips, None, index


def _python_option_scan(args):
    """(ignores_env, overrides_prefix) for the options in ``args`` after the
    interpreter. Stops where the program starts, so -E/-I/-X given to a
    script or after -c/-m belong to that program, not to Python."""
    ignores = None
    override = False
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--" or arg == "-" or not arg.startswith("-"):
            break
        if arg.startswith("--"):  # --version, --help, ...
            index += 2 if arg == "--check-hash-based-pycs" else 1
            continue
        letters = arg[1:]
        for pos, ch in enumerate(letters):
            if ch in "EI":
                ignores = ignores or "python -%s" % ch
            elif ch in "cm":
                return ignores, override
            elif ch in _PYTHON_VALUE_SHORT:
                value = letters[pos + 1:]
                if not value:
                    index += 1  # the value is the next argument
                    value = args[index] if index < len(args) else ""
                if ch == "X" and value.startswith("pycache_prefix"):
                    override = True
                break
        index += 1
    return ignores, override


def analyze_rerun_argv(argv):
    """(problem, python_index, inject) for a check's argv.

    ``inject`` is True when the interpreter would not see the rerun's
    bytecode environment (python -E / -I, ``env -i`` / ``-u PYTHON*`` /
    ``--unset`` / cache-variable assignments, through env, nice, timeout
    and similar wrappers), so ``-X pycache_prefix`` must be passed on its
    command line instead. ``problem`` is a reason to refuse the check: an
    explicit ``-X pycache_prefix`` in the argv (it would override ours), or
    an environment drop in front of something that is not recognised Python.
    -E/-I/-X that belong to a script, to -c/-m arguments or to another tool
    are not a match. A shell string or a wrapper this does not know
    (``sh -c "python -E ..."``) is not analysed."""
    if not argv or not all(isinstance(a, str) for a in argv):
        return "command must be a non-empty list of strings", None, False
    args = list(argv)
    strips = None
    index = 0
    while index < len(args):
        name = os.path.basename(args[index])
        if name[:1] == "g" and (name[1:] in _EXEC_WRAPPERS or name[1:] == "env"):
            name = name[1:]  # GNU coreutils prefix (gtimeout, genv, ...)
        rest = args[index + 1:]
        if _PYTHON_NAME_RE.match(name):
            ignores, override = _python_option_scan(rest)
            if override:
                return ("argv sets -X pycache_prefix, which would override the "
                        "rerun's bytecode cache redirect"), index, False
            return None, index, bool(ignores or strips)
        if name == "env":
            wrapped, fatal, offset = _env_wrapper_scan(rest)
            if fatal:
                return "%s drops the environment the rerun relies on" % fatal, None, False
            strips = strips or wrapped
            index += 1 + offset
            continue
        if name in _EXEC_WRAPPERS:
            valued = _EXEC_WRAPPERS[name]
            pos = 0
            seen_duration = name != "timeout"
            while pos < len(rest):
                arg = rest[pos]
                if arg.startswith("--") and len(arg) > 2:
                    full = _resolve_long(arg.split("=", 1)[0], _WRAPPER_LONG.get(name, {}))
                    pos += 2 if full and "=" not in arg \
                        and _WRAPPER_LONG[name][full] else 1
                elif arg.startswith("-") and len(arg) > 1:
                    pos += 2 if len(arg) == 2 and arg[1] in valued else 1
                elif not seen_duration:
                    seen_duration = True
                    pos += 1
                else:
                    break
            index += 1 + pos
            continue
        break
    if strips:
        return ("%s drops the environment the rerun relies on and the wrapped command "
                "is not recognised Python" % strips), None, False
    return None, None, False


def _outside_cache_dir_candidates():
    seen = []
    for path in (tempfile.gettempdir(), "/var/tmp", "/tmp", "/dev/shm"):
        if path not in seen:
            seen.append(path)
    return seen


def _make_cache_dir(repo):
    """A fresh bytecode cache directory, provably outside ``repo``.

    TMPDIR may point inside the tree, which would put the cache back under
    the tamper snapshot's blind spot; symlinks are resolved before the
    comparison. OSError when no location outside the repo can be had."""
    real_repo = os.path.realpath(repo)
    for base in _outside_cache_dir_candidates():
        try:
            path = tempfile.mkdtemp(prefix="jstack-pycache-", dir=base)
        except OSError:
            continue
        real = os.path.realpath(path)
        try:
            inside = os.path.commonpath([real, real_repo]) == real_repo
        except ValueError:
            inside = False
        if not inside:
            return path
        shutil.rmtree(path, ignore_errors=True)
    raise OSError("no bytecode cache directory outside the repository is available "
                  "(set TMPDIR to a location outside it)")


def rerun_commands(repo, checks, timeout_default=600):
    """Run checks independently. Nested shell interpreter argv is not analysed."""
    results = []
    for check in checks:
        for _ in range(check.get("required_passes", 1)):
            rows = _rerun_commands_once(repo, [check], timeout_default)
            if check.get("required_passes", 1) > 1:
                for row in rows:
                    row["run_id"] = str(uuid.uuid4())
            results.extend(rows)
    return results


def _rerun_commands_once(repo, checks, timeout_default=600):
    """Run mandatory command checks now in ``repo`` (cleaned environment).

    Returns [{check, result, exit_code, timed_out}]. Never a shell string.
    An empty or non-string argv fails that check only (reason in the row).
    Python that would ignore that environment (-E/-I, env -i, ...) gets
    ``-B -X pycache_prefix=<dir>`` injected into the executed argv only. A
    check that cannot be protected (its own -X pycache_prefix, or an env
    drop in front of a non-Python command) is reported as a failed rerun
    with a ``reason`` and is not run (fail closed). A nested interpreter
    behind a shell string (``sh -c "python -E ..."``) or an unknown wrapper
    is not analysed and runs with the plain environment only; see the
    known limits in reference/quality-policy.schema.md.
    """
    results = []
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "TZ")
           if k in os.environ}
    # The rerun must not dirty (or be poisoned by) the worktree the tamper
    # snapshot audits: PYTHONDONTWRITEBYTECODE stops Python children from
    # writing __pycache__/*.pyc into it, but does not stop them reading a
    # planted tree __pycache__/*.pyc; PYTHONPYCACHEPREFIX redirecting the
    # cache to a fresh per-check temp dir outside the repo stops both reads
    # and writes there, and keeps one check from poisoning the next.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for check in checks:
        if check.get("kind") != "command" or not check.get("mandatory"):
            continue
        argv = check.get("command")
        if not isinstance(argv, list):
            argv = [] if argv is None else [argv]
        timeout = check.get("timeout_seconds") or timeout_default
        invocation = None
        problem, py_index, inject = analyze_rerun_argv(argv)
        if problem:
            results.append({"check": check.get("id"), "result": "fail", "exit_code": None,
                            "timed_out": False,
                            "reason": "not run: %s" % problem})
            continue
        cache_dir = None
        try:
            cache_dir = _make_cache_dir(repo)
            command_env = dict(env, PYTHONPYCACHEPREFIX=cache_dir)
            exec_argv = argv
            if inject:
                # Only the argv given to subprocess; the check's recorded
                # command, hashes and result rows keep the policy's argv.
                exec_argv = argv[:py_index + 1] + ["-B", "-X", "pycache_prefix=" + cache_dir] \
                    + argv[py_index + 1:]
            if (check.get("result") or {}).get("bind_run"):
                invocation = enforcer.new_invocation(check["id"], git_head(repo))
                command_env = dict(command_env, JSTACK_INVOCATION=json.dumps(invocation))
            # A descendant retaining stdout cannot keep a pipe open on timeout.
            with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
                proc = subprocess.run(exec_argv, cwd=repo, env=command_env, stdin=subprocess.DEVNULL,
                                      stdout=stdout, stderr=stderr, timeout=float(timeout))
                if check.get("result"):
                    stdout.seek(0)
                    output = stdout.read(enforcer.MAX_OUTPUT_BYTES + 1)
            entry = {"check": check.get("id"), "result": "pass" if proc.returncode == 0 else "fail",
                     "exit_code": proc.returncode, "timed_out": False}
            if check.get("result"):
                ev = enforcer.evaluate(check["result"], proc.returncode, output, invocation=invocation)
                entry["output_sha256"] = ev["output_sha256"]
                if invocation:
                    entry["invocation_id"] = invocation["id"]
                entry["enforcer"] = ev
                entry["result"] = "pass" if ev["outcome"] == "pass" else "fail"
            results.append(entry)
        except subprocess.TimeoutExpired:
            results.append({"check": check.get("id"), "result": "fail",
                            "exit_code": None, "timed_out": True})
        except (OSError, ValueError) as exc:
            results.append({"check": check.get("id"), "result": "fail",
                            "exit_code": None, "timed_out": False, "reason": str(exc)})
        finally:
            if cache_dir:
                shutil.rmtree(cache_dir, ignore_errors=True)
    return results


# ----------------------------------------------------------------------
# Preflight + questions
# ----------------------------------------------------------------------

def question_context(graph, task, current_hash):
    """Hash of the inputs an answer binds to; a change reopens the question."""
    payload = {"policy": current_hash,
               "task": None if task is None else {
                   "id": task.get("id"), "title": task.get("title"),
                   "criteria": task.get("acceptance_criteria") or [],
                   "scope": task.get("scope") or [],
                   "traces_to": task.get("traces_to") or []}}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def answer_stale(graph, question, task=None, policy_hash=UNSET):
    """True when a recorded answer no longer applies.

    An answer binds the inputs of its task (``task_context_sha256``) and,
    with the policy hash, ``context_sha256``. The bound task is the
    question's ``task`` field, else ``task`` (the dependent task). The
    policy part is checked only when ``policy_hash`` is given (None means
    "no policy"). Unanswered or never-bound answers are not stale.
    """
    if not isinstance(question, dict) or not question.get("answered"):
        return False
    bound = task
    if question.get("task"):
        bound = next((t for t in (graph.get("tasks") or []) if isinstance(t, dict)
                      and t.get("id") == question["task"]), None)
    if question.get("task_context_sha256") \
            and question["task_context_sha256"] != question_context(graph, bound, None):
        return True
    if policy_hash is not UNSET and question.get("context_sha256") \
            and question["context_sha256"] != question_context(graph, bound, policy_hash):
        return True
    return False


def bind_answer(graph, question, task, policy_hash, text, now_iso):
    """Record an answer bound to ``task`` (or the run when None): both the
    task-input hash and the task-plus-policy hash, so a material change to
    either reopens the question."""
    question["answered"] = True
    question["answer"] = text
    question["context_sha256"] = question_context(graph, task, policy_hash)
    question["task_context_sha256"] = question_context(graph, task, None)
    question["answered_at"] = now_iso
    if task is not None:
        question["task"] = task.get("id")
    return question


def answer_task(graph, question, task_hint=None):
    """The task an answer binds to: the explicit hint, the question's task,
    or the first task whose blocked_by names the question; None for the run."""
    tasks = [t for t in (graph.get("tasks") or []) if isinstance(t, dict)]
    by_id = {t.get("id"): t for t in tasks}
    for tid in (task_hint, question.get("task")):
        if tid and tid in by_id:
            return by_id[tid]
    return next((t for t in tasks if question.get("id") in (t.get("blocked_by") or [])), None)


def load_proposals(repo):
    """(proposals, error) from the pending policy proposals file; never raises."""
    if not repo:
        return [], None
    path = os.path.join(repo, PROPOSALS_REL_PATH)
    if not os.path.exists(path):
        return [], None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        return [], "%s is unreadable (%s)" % (PROPOSALS_REL_PATH, exc)
    items = data.get("proposals") if isinstance(data, dict) else None
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        return [], "%s must hold {\"proposals\": [...]}" % PROPOSALS_REL_PATH
    return items, None


def build_preflight(graph, policy, resolved, task_id=None, available_skills=None,
                    require_flag=False, proposals=None, repo=None):
    """Read-only resolved plan: goal, checks, open questions, blockers."""
    current_hash = resolved.get("hash") if resolved else None
    questions_by_id = {}
    for q in graph.get("questions") or []:
        if isinstance(q, dict) and q.get("id"):
            questions_by_id[q["id"]] = q
    tasks_out, blockers = [], []
    policy_state = (resolved or {}).get("state")
    required_missing = policy_state == "absent" and policy_required(graph, resolved, require_flag)
    policy_blocked = required_missing or policy_state == "invalid"
    if required_missing:
        blockers.append({"task": None, "kind": "policy",
                         "reason": "required project policy is missing"})
    if policy_state == "invalid":
        blockers.append({"task": None, "kind": "policy",
                         "reason": "invalid policy: %s" % "; ".join(resolved.get("errors") or [])})
    for task in graph.get("tasks") or []:
        if not isinstance(task, dict) or not task.get("id"):
            continue
        if task_id and task.get("id") != task_id:
            continue
        readiness = readiness_blockers(policy, task, repo)
        blockers.extend(readiness)
        task_questions = []
        required_qs = []
        for dep in task.get("blocked_by") or []:
            q = questions_by_id.get(dep)
            if q is None:
                continue
            stale = answer_stale(graph, q, task, current_hash)
            answered = bool(q.get("answered")) and not stale
            entry = {"id": dep, "text": q.get("text") or "", "required": True,
                     "task": task.get("id"), "answered": answered,
                     "stale_answer": stale, "recommendation": q.get("recommendation")}
            task_questions.append(entry)
            if not answered:
                required_qs.append(entry)
        # Unblocked-by questions attached to this task via a `task` field.
        for qid, q in questions_by_id.items():
            if q.get("task") == task.get("id") and qid not in (task.get("blocked_by") or []):
                stale = answer_stale(graph, q, task, current_hash)
                answered = bool(q.get("answered")) and not stale
                entry = {"id": qid, "text": q.get("text") or "",
                         "required": bool(q.get("required")), "task": task.get("id"),
                         "answered": answered, "stale_answer": stale,
                         "recommendation": q.get("recommendation")}
                task_questions.append(entry)
                if entry["required"] and not answered:
                    required_qs.append(entry)
        mandatory, advisory, missing = [], [], []
        for check in applicable_checks(graph, policy, task):
            summary = {"id": check.get("id"), "kind": check.get("kind"),
                       "stage": check.get("stage"), "criteria": check.get("criteria") or [],
                       "origin": check.get("origin"), "skill": check.get("skill"),
                       "command": check.get("command")}
            (mandatory if check.get("mandatory") else advisory).append(summary)
            if check.get("kind") == "review" and check.get("mandatory"):
                if available_skills is not None and check.get("skill") not in available_skills:
                    missing.append({"check": check.get("id"), "kind": "reviewer",
                                    "reason": "required reviewer %s is unavailable" % check.get("skill")})
                    blockers.append({"task": task.get("id"), "kind": "reviewer",
                                     "check": check.get("id"),
                                     "reason": "required reviewer %s unavailable; independent "
                                               "tasks continue, this review is blocked" % check.get("skill")})
                elif available_skills is None:
                    missing.append({"check": check.get("id"), "kind": "reviewer",
                                    "reason": "reviewer availability unknown for %s" % check.get("skill")})
        for entry in required_qs:
            blockers.append({"task": task.get("id"), "kind": "question", "question": entry["id"],
                             "reason": "required question %s unanswered%s"
                                       % (entry["id"], " (earlier answer stale)" if entry["stale_answer"] else "")})
        scope = task_authorized_scope(policy, task)
        tasks_out.append({
            "id": task.get("id"), "title": task.get("title"), "status": task.get("status"),
            "traces_to": task.get("traces_to") or [],
            "acceptance_criteria": task.get("acceptance_criteria") or [],
            "blocked_by": task.get("blocked_by") or [], "authorized_scope": scope,
            "implementation_blocked": policy_blocked or scope == "planning" or bool(readiness),
            "mandatory_checks": mandatory, "advisory_checks": advisory,
            "missing": missing, "questions": task_questions,
            "ready": not policy_blocked and not readiness and all(
                _is_satisfied(graph, questions_by_id, d, task, current_hash)
                for d in task.get("blocked_by") or [])})
    suggestions = []
    if policy_state == "absent" and not required_missing:
        suggestions.append({
            "id": "Q-policy-suggest", "required": False, "task": None, "answered": False,
            "text": "No project policy found. Keep the current checks, add a review "
                    "for this run, or define a reusable project policy?",
            "recommendation": "Keep the current checks for this run; define a policy "
                              "only if these checks should apply to every run.",
            "consequence": "Optional: does not block work and is never persisted silently."})
    sources = (policy or {}).get("sources") or {}
    return {"policy": {"state": resolved.get("state") if resolved else "absent",
                       "hash": current_hash,
                       "version": resolved.get("version") if resolved else None,
                       "source": resolved.get("source") if resolved else None,
                       "required_missing": required_missing},
            "sources": sources,
            "goal": " ".join("%s: %s" % (t["id"], t.get("title") or "") for t in tasks_out) or "no tasks",
            "tasks": tasks_out, "suggestions": suggestions, "blockers": blockers,
            "proposals": list(proposals or []),
            "ok": not blockers}


def _is_satisfied(graph, questions_by_id, dep, task=None, policy_hash=UNSET):
    if dep in questions_by_id:
        question = questions_by_id[dep]
        return bool(question.get("answered")) \
            and not answer_stale(graph, question, task, policy_hash)
    for task in graph.get("tasks") or []:
        if isinstance(task, dict) and task.get("id") == dep:
            return task.get("status") in ("integrated", "verified", "done")
    return False


def brief_lines(graph, policy, task, repo=None):
    """Builder/reviewer brief lines: the requirement and decision sources
    (path, revision, sha256), the criteria and the applicable checks.
    Sources are read at the task's base, else HEAD of ``repo``."""
    lines = ["quality checks for %s (criteria %s):"
             % (task.get("id"), ", ".join(task.get("acceptance_criteria") or []) or "-")]
    rev = task.get("base_sha") or git_head(repo)
    hashes = source_hashes(repo, policy, rev) if repo and rev else None
    for kind, value in sorted(((policy or {}).get("sources") or {}).items()):
        for path in ([value] if isinstance(value, str) else list(value or [])):
            digest = (hashes or {}).get(path)
            lines.append("  - source %s: %s @ %s sha256 %s"
                         % (kind, path, rev or "-", digest or "unknown"))
    applicable = applicable_checks(graph, policy, task)
    if not applicable:
        lines.append("  - none configured (project policy absent or no check applies)")
    for check in applicable:
        level = "mandatory" if check.get("mandatory") else "advisory"
        detail = (" ".join(check.get("command") or []) if check.get("kind") == "command"
                  else "independent review skill %s" % check.get("skill"))
        lines.append("  - [%s/%s] %s: %s (criteria %s)"
                     % (level, check.get("stage"), check.get("id"), detail,
                        ", ".join(check.get("criteria") or [])))
    scope = task_authorized_scope(policy, task)
    if scope != "implementation":
        lines.append("  - authorized scope: %s (implementation %s)"
                     % (scope, "blocked" if scope == "planning" else "limited"))
    return lines


# ----------------------------------------------------------------------
# Structured review results
# ----------------------------------------------------------------------

def validate_review_result(result):
    """Errors for a structured review result file; [] when recordable."""
    errors = []
    if not isinstance(result, dict):
        return ["review result must be a JSON object"]
    for field in ("check_id", "verdict", "sha", "skill", "reviewer"):
        if not result.get(field):
            errors.append("review result missing %s" % field)
    if result.get("verdict") not in ("pass", "fail"):
        errors.append("review result verdict must be pass or fail")
    if result.get("status", "completed") not in ("completed", "timeout", "error"):
        errors.append("review result status must be completed, timeout or error")
    if result.get("sha") and not _SHA_RE.match(str(result["sha"])):
        errors.append("review result sha must be a full 40-hex SHA")
    skill = result.get("skill")
    if isinstance(skill, str) and not _SKILL_RE.match(skill):
        errors.append("review result skill must be 'name@version'")
    criteria = result.get("criteria")
    if criteria is not None and not _str_list(criteria):
        errors.append("review result criteria must be a list of criterion ids")
    for i, finding in enumerate(result.get("findings") or []):
        if not isinstance(finding, dict):
            errors.append("review result findings[%d] must be an object" % i)
            continue
        for field in ("id", "criterion", "severity", "message"):
            if not finding.get(field):
                errors.append("review result findings[%d] missing %s" % (i, field))
        if finding.get("severity") and finding.get("severity") not in SEVERITIES:
            errors.append("review result findings[%d] severity must be one of %s"
                          % (i, ", ".join(SEVERITIES)))
    if result.get("verdict") == "pass" and result.get("status", "completed") != "completed":
        errors.append("a timed-out or errored review cannot be recorded as pass")
    return errors

