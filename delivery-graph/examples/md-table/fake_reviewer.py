#!/usr/bin/env python3
"""Deterministic fake independent reviewer for tests and the demo.

No AI provider is involved. It inspects the diff base..head and fails
with a blocker AC3 finding when a second table parser was introduced
(a new/changed file other than src/table_parser.py that defines its own
``parse_table``/``split_cells``, or a *parser2* file). Otherwise it
passes. Output is the structured result JSON that
``makeitso quality record-review`` consumes.
"""

import argparse
import json
import subprocess
import sys


def diff_files(repo, base, head):
    """Changed paths base..head: both sides of a rename, never quoted."""
    proc = subprocess.run(["git", "-C", repo, "-c", "core.quotePath=false", "diff",
                           "--name-only", "-z", "--no-renames", base, head, "--"],
                          capture_output=True)
    if proc.returncode != 0:
        return []
    return [raw.decode("utf-8", "surrogateescape") for raw in proc.stdout.split(b"\0") if raw]


def file_at(repo, ref, path):
    """File content at ``ref`` as text; binary bytes never crash the review."""
    proc = subprocess.run(["git", "-C", repo, "show", "%s:%s" % (ref, path)],
                          capture_output=True)
    return proc.stdout.decode("utf-8", "replace") if proc.returncode == 0 else ""


def review(repo, base, head):
    findings = []
    for path in diff_files(repo, base, head):
        if path == "src/table_parser.py":
            continue
        content = file_at(repo, head, path)
        defines_parser = ("def parse_table" in content or "def split_cells" in content)
        second_parser_name = "parser2" in path.rsplit("/", 1)[-1]
        if defines_parser or second_parser_name:
            findings.append({
                "id": "F1", "criterion": "AC3", "severity": "blocker",
                "message": "%s introduces a second parser; reuse src/table_parser.py "
                           "per the architecture rule" % path})
    verdict = "fail" if findings else "pass"
    return verdict, findings


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--check-id", default="compat-review")
    parser.add_argument("--skill", default="compat-review@1")
    parser.add_argument("--reviewer", default="fake-reviewer")
    parser.add_argument("--runner", default="fake-runner")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    verdict, findings = review(args.repo, args.base, args.head)
    result = {
        "check_id": args.check_id,
        "verdict": verdict,
        "status": "completed",
        "sha": args.head,
        "skill": args.skill,
        "reviewer": args.reviewer,
        "runner": args.runner,
        "run_id": args.run_id,
        "criteria": ["AC1", "AC2", "AC3"],
        "findings": findings,
    }
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, sort_keys=True)
    print("fake reviewer: %s (%d finding(s)) -> %s" % (verdict, len(findings), args.out))
    return 0 if verdict == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
