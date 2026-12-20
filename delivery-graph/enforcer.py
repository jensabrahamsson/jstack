"""Generic support for external enforcer tools in policy command checks.

A command check may carry an optional ``result`` block:

    "result": {"exit_codes": {"0": "pass", "2": "missing", "3": "invalid"},
               "format": "json",
               "require": ["R-1", "R-2"]}

``exit_codes`` maps exit codes to pass|fail|missing|invalid (default:
0 pass, anything else fail). With ``format: "json"`` the tool's stdout
must be a list of assessments ``{"rule", "status": pass|fail|missing,
"evidence"?}`` (or ``{"assessments": [...]}``). ``require`` lists rule
ids the check must cover; the check passes only if the exit code maps
to pass AND every required rule has exactly one assessment with status
pass. Everything else fails closed. No domain knowledge lives here.
Standard library only.
"""

import hashlib
import json
import re
import secrets

OUTCOMES = ("pass", "fail", "missing", "invalid")
STATUSES = ("pass", "fail", "missing")
RESULT_FIELDS = ("exit_codes", "format", "require", "require_pass", "bind_run")
MAX_OUTPUT_BYTES = 1024 * 1024


def validate_result(result, prefix="check.result"):
    """Errors for a ``result`` block; [] when valid."""
    if not isinstance(result, dict):
        return ["%s must be an object" % prefix]
    errors = []
    unknown = sorted(set(result) - set(RESULT_FIELDS))
    if unknown:
        errors.append("%s: unknown field(s) %s (want %s)"
                      % (prefix, ", ".join(unknown), ", ".join(RESULT_FIELDS)))
    codes = result.get("exit_codes")
    if codes is not None:
        if not isinstance(codes, dict) or not codes:
            errors.append("%s.exit_codes must be a non-empty object" % prefix)
        else:
            for key, value in codes.items():
                if not (isinstance(key, str) and key.lstrip("-").isdigit()):
                    errors.append("%s.exit_codes key %r must be an integer string" % (prefix, key))
                if value not in OUTCOMES:
                    errors.append("%s.exit_codes[%s] must be one of %s"
                                  % (prefix, key, ", ".join(OUTCOMES)))
    fmt = result.get("format")
    if fmt is not None and fmt != "json":
        errors.append("%s.format must be \"json\"" % prefix)
    require = result.get("require")
    if "require_pass" in result and not isinstance(result["require_pass"], bool):
        errors.append("%s.require_pass must be a boolean" % prefix)
    if result.get("require_pass") and (fmt != "json" or not require):
        errors.append("%s.require_pass needs JSON and at least one required rule" % prefix)
    if "bind_run" in result and not isinstance(result["bind_run"], bool):
        errors.append("%s.bind_run must be a boolean" % prefix)
    if result.get("bind_run") and not result.get("require_pass"):
        errors.append("%s.bind_run needs require_pass" % prefix)
    if require is not None:
        if not isinstance(require, list) or not require \
                or not all(isinstance(r, str) and r.strip() for r in require):
            errors.append("%s.require must be a non-empty list of rule ids" % prefix)
        elif len(set(require)) != len(require):
            errors.append("%s.require must not repeat a rule id" % prefix)
        if fmt != "json":
            errors.append("%s.require needs format \"json\"" % prefix)
    return errors


def map_exit(result, exit_code):
    """Outcome for an exit code under the (optional) mapping."""
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        return "fail"
    codes = (result or {}).get("exit_codes")
    if codes is None:
        return "pass" if exit_code == 0 else "fail"
    return codes.get(str(exit_code), "fail")


def _assessments(data):
    if isinstance(data, dict):
        data = data.get("assessments")
    if not isinstance(data, list):
        return None, "output is not a list of assessments"
    seen = {}
    problems = []
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("rule"), str) \
                or not item["rule"].strip():
            return None, "assessment without a rule id"
        if item.get("status") not in STATUSES:
            return None, "assessment %s has invalid status %r" % (item["rule"], item.get("status"))
        seen.setdefault(item["rule"], []).append(item["status"])
    return seen, problems


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("ambiguous JSON")
    return obj


def _invalid_constant(value):
    raise ValueError("non-JSON constant")


def parse_strict_json(text):
    """Reject ambiguous fields in policy and evidence at every nesting level."""
    try:
        return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    except RecursionError as exc:
        raise ValueError("JSON nesting too deep") from exc


def new_invocation(check_id, revision):
    """Public correlation data. A trusted runner must still verify the actual work."""
    if not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("bind_run requires a checked-out commit")
    return {"id": secrets.token_hex(16), "check": check_id, "revision": revision}


def evaluate(result, exit_code, stdout, truncated=False, invocation=None):
    """Evaluate one run. ``stdout`` is bytes (at most MAX_OUTPUT_BYTES kept).

    Returns {outcome, exit_outcome, rules: {rule: status|duplicate},
    problems: [...], output_sha256, required}. Never raises.
    """
    result = result or {}
    stdout = stdout or b""
    exit_outcome = map_exit(result, exit_code)
    required = list(result.get("require") or [])
    out = {"outcome": exit_outcome, "exit_outcome": exit_outcome, "rules": {},
           "problems": [], "required": required,
           "output_sha256": hashlib.sha256(stdout).hexdigest()}
    if result.get("format") != "json":
        return out
    if truncated or len(stdout) > MAX_OUTPUT_BYTES:
        out["problems"].append("output exceeds %d bytes" % MAX_OUTPUT_BYTES)
        out["outcome"] = "invalid"
        return out
    try:
        data = parse_strict_json(stdout.decode("utf-8"))
    except ValueError:
        out["problems"].append("output is not valid JSON")
        out["outcome"] = "invalid"
        return out
    if result.get("require_pass"):
        if not isinstance(data, dict):
            out["problems"].append("strict report must be a JSON object")
            out["outcome"] = "invalid"
            return out
        if data.get("verdict") != "PASS" or data.get("blockers") != []:
            out["problems"].append("expected explicit PASS with an empty blockers list")
            out["outcome"] = "fail"
            return out
        if result.get("bind_run"):
            if not invocation or data.get("invocation") != invocation:
                out["problems"].append("report does not match this command invocation")
                out["outcome"] = "invalid"
                return out
            out["invocation"] = invocation
        out.update(verdict="PASS", blockers=[])
    seen, problem = _assessments(data)
    if seen is None:
        out["problems"].append(problem)
        out["outcome"] = "invalid"
        return out
    for rule, statuses in seen.items():
        out["rules"][rule] = statuses[0] if len(statuses) == 1 else "duplicate"
    if exit_outcome != "pass":
        return out
    bad = []
    for rule in required:
        status = out["rules"].get(rule)
        if status is None:
            bad.append("required rule %s has no assessment" % rule)
        elif status == "duplicate":
            bad.append("required rule %s has duplicate/contradictory assessments" % rule)
        elif status != "pass":
            bad.append("required rule %s is %s" % (rule, status))
    for rule, status in out["rules"].items():
        if rule not in required and status != "pass":
            bad.append("rule %s is %s" % (rule, status))
    if bad:
        out["problems"].extend(bad)
        out["outcome"] = "fail"
    return out


def enforcer_problem(check, record):
    """Reason string when a cli-run record does not satisfy a check's
    ``result`` block, else None. Checks the stored evaluation against the
    policy's own (base) block, never against what the record claims."""
    result = check.get("result")
    if not result:
        return None
    ev = record.get("enforcer")
    if not isinstance(ev, dict):
        return "no enforcer evaluation recorded"
    if map_exit(result, record.get("exit_code")) != "pass":
        return "recorded exit code does not map to pass"
    if ev.get("outcome") != "pass":
        return "enforcer outcome is %s" % ev.get("outcome")
    if result.get("require_pass"):
        if ev.get("verdict") != "PASS" or ev.get("blockers") != []:
            return "missing explicit PASS with empty blockers"
        if ev.get("exit_outcome") != "pass":
            return "missing or contradictory exit outcome"
        if ev.get("problems") != []:
            return "expected an empty evaluation problems list"
        if result.get("bind_run"):
            run_id = record.get("invocation_id")
            if (not isinstance(run_id, str) or not re.fullmatch("[0-9a-f]{32}", run_id)
                    or ev.get("invocation") != {"id": run_id, "check": check["id"],
                                                "revision": record.get("revision")}):
                return "missing or inconsistent invocation"
        digest = record.get("output_sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) \
                or ev.get("output_sha256") != digest:
            return "missing or inconsistent output digest"
    required = ev.get("required", [])
    if not isinstance(required, list) or not all(isinstance(r, str) for r in required) \
            or sorted(required) != sorted(result.get("require") or []):
        return "recorded required rules differ from the policy"
    rules = ev.get("rules") or {}
    if not isinstance(rules, dict) or any(status != "pass" for status in rules.values()):
        return "invalid or non-passing assessment"
    for rule in result.get("require") or []:
        if rules.get(rule) != "pass":
            return "required rule %s is not recorded as pass" % rule
    return None
