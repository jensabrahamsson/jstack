"""Consume independently verified readiness reports. Never issue approvals.

A trusted publisher verifies signatures and freshness before placing reports
outside the checkout. Project policy selects the scope, pin and activities.
Neither a plan field nor a command supplied by a project can grant approval.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

STAGES = ("HD-01", "HD-02", "HD-03")
FIELDS = {"id", "project", "scope", "revision", "tasks", "activities"}
MAX_REPORT = 1024 * 1024


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _names(value):
    return (isinstance(value, list) and bool(value) and all(map(_text, value))
            and len(set(value)) == len(value))


def _digest(value):
    return _text(value) and re.fullmatch("[0-9a-f]{64}", value)


def validate(rules):
    if not isinstance(rules, list) or not rules:
        return ["policy.readiness must be a non-empty list"]
    errors, ids = [], set()
    for i, rule in enumerate(rules):
        if (not isinstance(rule, dict) or set(rule) - {"required_checks"} != FIELDS
                or not all(_text(rule[k]) for k in ("project", "scope", "id", "revision"))
                or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]*", rule["id"])
                or not re.fullmatch("[0-9a-f]{40}", rule["revision"])
                or not _names(rule["tasks"]) or not _names(rule["activities"])
                or rule["id"] in ids):
            errors.append("invalid or duplicate policy.readiness[%d] (expected %s)"
                          % (i, ", ".join(sorted(FIELDS))))
        else:
            ids.add(rule["id"])
    return errors


def check_links(rules, checks):
    """Ensure each declared obligation has a candidate command that cannot skip its tasks."""
    by_id = {c["id"]: c for c in checks}
    errors = []
    for rule in rules:
        if "required_checks" not in rule:
            continue
        links = rule["required_checks"]
        if not isinstance(links, dict) or not links:
            errors.append("readiness %s: required_checks must be a non-empty object" % rule["id"])
            continue
        for cid, ids in links.items():
            check = by_id.get(cid, {})
            result = check.get("result") or {}
            selector = check.get("applies_to") or {}
            if (not _names(ids) or check.get("kind") != "command" or not check.get("mandatory")
                    or check.get("stage") != "candidate" or not result.get("require_pass")
                    or not set(ids).issubset(result["require"])
                    or (selector and not set(rule["tasks"]).issubset(selector.get("tasks", [])))):
                errors.append("readiness %s: required_checks[%s] needs a mandatory strict candidate "
                              "command covering every listed rule and task" % (rule["id"], cid))
    return errors


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate report key")
    return result


def _report(repo, specs, name, ci):
    directory = os.environ.get("JSTACK_READINESS_DIR")
    if not directory or not Path(directory).is_absolute():
        raise ValueError("set JSTACK_READINESS_DIR to a trusted absolute directory")
    root = Path(directory).resolve(strict=True)
    path = root / (name + ".json")
    if (path.is_symlink() or not path.is_file()
            or any(root.is_relative_to(Path(r).resolve()) for r in (repo, specs))):
        raise ValueError("need a regular report outside both checkouts")
    if ci and any(os.access(p, os.W_OK) for p in (root, path)):
        raise ValueError("CI requires a read-only readiness store and report")
    with path.open("rb") as stream:
        raw = stream.read(MAX_REPORT + 1)
    if len(raw) > MAX_REPORT:
        raise ValueError("oversized readiness report")
    report = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(report, dict):
        raise ValueError("invalid readiness report")
    return report


def _artifact(repo, pin, path, digest):
    if (not _text(path) or "\\" in path or "\x00" in path or not _digest(digest)
            or any(p in ("", ".", "..") for p in path.split("/"))):
        return False
    git = ["git", "--no-replace-objects", "-C", str(repo), "--literal-pathspecs"]
    entry = subprocess.run(git + ["ls-tree", "-z", pin, "--", path],
                           capture_output=True, check=True, timeout=30).stdout
    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
        return False
    # Compare both the committed artifact and the currently supplied checkout.
    source = Path(repo) / path
    if source.resolve() != source or not source.is_file():
        return False
    if hashlib.sha256(source.read_bytes()).hexdigest() != digest:
        return False
    data = subprocess.run(git + ["cat-file", "blob", pin + ":" + path],
                          capture_output=True, check=True, timeout=30).stdout
    return bool(data.strip()) and hashlib.sha256(data).hexdigest() == digest


def _problems(rule, report, task, specs):
    if report.get("version") != 1 or any(report.get(k) != rule[k]
                                          for k in ("project", "scope", "revision")):
        return ["wrong project, scope or specification revision"]
    # ls-tree also accepts trees and annotated tags with identical files.
    kind = subprocess.run(["git", "--no-replace-objects", "-C", str(specs),
                           "cat-file", "-t", rule["revision"]], capture_output=True, timeout=30)
    if kind.returncode or kind.stdout.strip() != b"commit":
        return ["specification revision must name a commit in the supplied repository"]
    problems = []
    if (report.get("boundary") != "ready" or report.get("preflightEligible") is not True
            or report.get("blockers") != [] or report.get("optionStatus") != "approved"
            or not _text(report.get("selectedOption"))):
        problems.append("implementation boundary, selected option or open blockers prevent handoff")
    for field, key in (("requirements", "traces_to"), ("cases", "acceptance_criteria")):
        ids = report.get(field)
        if not _names(ids) or not set(task.get(key) or []) <= set(ids):
            problems.append("uncovered %s" % field)
    decisions = report.get("decisions")
    for stage in STAGES:
        row = decisions.get(stage) if isinstance(decisions, dict) else None
        proof = row.get("proof") if isinstance(row, dict) else None
        if (not isinstance(proof, dict) or row.get("status") != "verified"
                or not _digest(row.get("digest")) or not _digest(proof.get("sha256"))
                or not _text(proof.get("by")) or not _text(proof.get("reference"))):
            problems.append("requires verified human decision " + stage)
    activities = report.get("activities")
    for name in rule["activities"]:
        row = activities.get(name) if isinstance(activities, dict) else None
        if (not isinstance(row, dict) or row.get("status") not in ("completed", "reused")
                or not _text(row.get("version")) or not _names(row.get("artifacts"))
                or not isinstance(row.get("sha256"), dict)):
            problems.append("missing required activity " + name)
            continue
        for path in row["artifacts"]:
            if not _artifact(specs, rule["revision"], path, row["sha256"].get(path)):
                problems.append("missing or stale artifact for %s: %s" % (name, path))
    return problems


def blockers(policy, task, repo, ci=False):
    """Match only affected tasks. CI passes tasks from the protected base."""
    result = []
    for rule in (policy or {}).get("readiness", []):
        if task.get("id") not in rule["tasks"]:
            continue
        try:
            if not repo:
                raise ValueError("repository unavailable")
            specs = Path(os.environ.get("JSTACK_SPECS_REPO") or repo).resolve(strict=True)
            report = _report(repo, specs, rule["id"], ci)
            problems = _problems(rule, report, task, specs)
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            problems = ["readiness evidence unavailable (%s)" % exc]
        for reason in problems:
            result.append({"kind": "readiness", "task": task["id"], "check": None,
                           "reason": "%s: %s" % (rule["id"], reason)})
    return result
