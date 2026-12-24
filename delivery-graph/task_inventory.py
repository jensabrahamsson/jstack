"""Read-only inventory of tracked inputs and changes. No authorship inference."""
import json
import os
import re
import subprocess


def _git(repo, *args):
    if not repo:
        raise ValueError("no repository")
    # Read exact objects. Do not fetch a missing commit or invoke an external diff.
    proc = subprocess.run(["git", "--no-replace-objects", "-C", repo, *args],
                          capture_output=True, timeout=30, check=True,
                          env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"})
    return proc.stdout


def _tree(repo, sha):
    entries = {}
    for entry in _git(repo, "ls-tree", "-rz", "--full-tree", sha).split(b"\0"):
        if entry:
            info, path = entry.split(b"\t", 1)
            mode, kind, oid = info.decode("ascii").split()
            # Preserve even non-UTF8 names losslessly in the JSON string.
            entries[path.decode("utf-8", "surrogateescape")] = dict(mode=mode, type=kind, oid=oid)
    return entries


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate inventory key")
    return result


def compare(repo, task, expected_inputs=None):
    """Use only the immutable pair recorded in the plan, even if a branch has moved."""
    base, tip = (task.get(k) for k in ("base_sha", "tip_sha"))
    for sha in (base, tip):
        if not isinstance(sha, str) or not re.fullmatch(r"[a-fA-F0-9]{40}", sha):
            raise ValueError("inventory requires a recorded full base and tip")
        if _git(repo, "cat-file", "-t", sha).strip() != b"commit":
            raise ValueError("expected commit objects")
    _git(repo, "merge-base", "--is-ancestor", base, tip)
    start, end = _tree(repo, base), _tree(repo, tip)
    original = {}
    for path, info in start.items():
        original.setdefault(info["oid"], []).append(path)
    changes = []
    for path in sorted(start.keys() | end.keys()):
        before, after = start.get(path), end.get(path)
        if before == after:
            continue
        kind = "added" if before is None else "deleted" if after is None else "modified"
        changes.append(dict(path=path, change=kind, before=before, after=after,
                            matching_input_paths=original.get(after["oid"], []) if after else []))
    result = dict(task=task["id"], base_sha=base, tip_sha=tip, inputs=start, changes=changes,
                  boundary="Recorded Git trees only. No authorship, external input or review claim.")
    if expected_inputs is not None:
        with open(expected_inputs, "rb") as stream:
            expected = json.load(stream, object_pairs_hook=_unique)
        if not isinstance(expected, dict):
            raise ValueError("expected a JSON object mapping input paths to Git entries")
        result["input_mismatches"] = sorted(path for path in start.keys() | expected.keys()
                                             if path not in start or start[path] != expected.get(path))
    return result
