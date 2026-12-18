#!/usr/bin/env python3
"""Tiny generic fake enforcer for tests and docs.

Usage: fake_enforcer.py --format json --require R-1,R-2 [--mode MODE] < input
Reads a JSON object {rule: status} on stdin (or --assess R-1=pass,R-2=fail) and prints assessments.
Exit codes: 0 all required pass, 1 requirement failed, 2 missing
evidence, 3 invalid configuration. --mode raw prints stdin verbatim,
--mode big prints oversized output, --mode dup duplicates the first rule.
"""
import json
import sys


def main(argv):
    opts = dict(zip(argv[::2], argv[1::2]))
    required = [r for r in opts.get("--require", "").split(",") if r]
    mode = opts.get("--mode", "")
    if "--assess" in opts:  # R-1=pass,R-2=fail instead of stdin
        data = json.dumps(dict(p.split("=", 1) for p in opts["--assess"].split(",")))
    else:
        data = sys.stdin.read()
    if mode == "raw":
        sys.stdout.write(data)
        return 0
    if mode == "big":
        sys.stdout.write("[" + " " * (2 * 1024 * 1024) + "]")
        return 0
    try:
        given = json.loads(data or "{}")
    except ValueError:
        return 3
    out = [{"rule": r, "status": given[r]} for r in given]
    if mode == "dup" and out:
        out.append({"rule": out[0]["rule"], "status": "fail"})
    print(json.dumps(out))
    if not required:
        return 3
    if any(r not in given for r in required):
        return 2
    return 0 if all(given[r] == "pass" for r in required) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
