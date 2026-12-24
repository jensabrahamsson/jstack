"""Quality scheduling: the next required action per task (planning only).

`makeitso quality next` derives, from the quality policy, the plan graph and
the recorded evidence, what each task needs next. It reuses
``quality.evaluate_checks`` and the bounded-repair guards; it never runs a
command, starts an agent or writes the plan. Callers pass the CLI's own
helpers in (``satisfied``, ``repair_errors``), so this module has no import
cycle with ``jstack_cli``.

Action kinds: ``run_check``, ``run_review``, ``repair``, ``escalate``
(operator: budget exhausted or invalid policy), ``answer_question`` (a
decision, not a defect), ``candidate_verification``, ``start``,
``transition`` (nothing left but the move), ``wait`` (an agent or another
task is working). Every kind except none counts as remaining work.
"""

import shlex

import quality

KINDS = ("run_check", "run_review", "repair", "escalate", "answer_question",
         "candidate_verification", "start", "transition", "wait")
TERMINAL = ("integrated", "verified", "done", "stopped")
NEXT_STATUS = {"in_progress": "review", "review": "integrated"}


def _cmd(plan, *argv, repo=None):
    full = ["makeitso", "--plan", plan]
    if repo:
        full.extend(["--repo", repo])
    full.extend(str(a) for a in argv)
    return full, " ".join(shlex.quote(a) for a in full)


def _action(kind, task_id, reason, plan=None, argv=None, commands=None, repo=None, **extra):
    act = {"kind": kind, "task": task_id, "reason": reason}
    if argv:
        act["argv"], act["command"] = _cmd(plan, *argv, repo=repo)
    if commands:
        act["commands"] = [dict(zip(("argv", "command"), _cmd(plan, *c))) if isinstance(c, list)
                           else {"argv": None, "command": c} for c in commands]
    act.update(extra)
    return act


def _budget(task, repair_errors, max_rounds):
    repair = task.get("repair") or {}
    attempts = len(repair.get("attempts") or [])
    max_attempts = repair.get("max_attempts")
    rounds = task.get("review_rounds")
    rounds = rounds if isinstance(rounds, int) else 0
    errors = list(repair_errors(task, "repairing")) if repair_errors else []
    if isinstance(max_rounds, int) and rounds >= max_rounds:
        errors.append("review rounds exhausted (%d/%d)" % (rounds, max_rounds))
    return {"attempts_used": attempts, "max_attempts": max_attempts,
            "attempts_left": (max_attempts - attempts) if isinstance(max_attempts, int) else None,
            "review_rounds": rounds, "max_review_rounds": max_rounds,
            "exhausted": bool(errors), "errors": errors}


def _blocker_action(plan, task, blocker, budget, repo=None):
    tid, check = task["id"], blocker.get("check")
    state, kind = blocker.get("state"), blocker.get("kind")
    reason = blocker.get("reason")
    if kind == "policy":
        return _action("escalate", tid, reason, to="operator")
    if kind == "diff" or check is None:
        return _repair_or_escalate(tid, reason, budget, check)
    if state == "fail":
        category = blocker["failure_class"]
        if category in ("infrastructure", "integration"):
            hint = ("restore the runner or correct tool input before retrying"
                    if category == "infrastructure" else "isolate the failing combination before repair")
            return _action("escalate", tid, "%s; %s" % (reason, hint), to="operator",
                           check=check, failure_class=category, evidence=blocker["evidence"])
        return dict(_repair_or_escalate(tid, reason, budget, check), failure_class=category)
    if kind == "command":
        crit = ",".join(blocker.get("criteria") or []) or "AC1"
        return _action("run_check", tid, reason, plan,
                       ["run-verification", tid, "--criteria", crit, "--check-id", check],
                       check=check, state=state, stage=blocker.get("stage"),
                       origin=blocker.get("origin"), repo=repo)
    skill = blocker.get("skill")
    head = blocker.get("revision") or "<reviewed-sha>"
    return _action(
        "run_review", tid, reason, plan,
        commands=[["run", "register", "--task", tid, "--role", "reviewer", "--vendor", "<vendor>",
                   "--model", "<model>", "--skill", skill, "--head", head],
                  "run the reviewer through an agent profile, then finish its run",
                  ["quality", "record-review", tid, "--result-file", "<result.json>"]],
        check=check, state=state, skill=skill, stage=blocker.get("stage"))


def _repair_or_escalate(tid, reason, budget, check):
    if budget["exhausted"]:
        return _action("escalate", tid,
                       "%s; repair budget exhausted (%s): new diagnosis or operator decision "
                       "required" % (reason, "; ".join(budget["errors"])),
                       to="operator", check=check, budget=budget)
    return _action("repair", tid, reason, check=check, budget=budget)


def plan_task(graph, policy, resolved, task, plan, repo, satisfied, repair_errors=None,
              max_review_rounds=None, opted=True, checkout=None, transition_guard=None, design_guard=None):
    """Ordered actions one task needs next; [] when nothing is required."""
    tid, status = task["id"], task.get("status")
    if status in TERMINAL and status != "integrated":
        if status != "verified" or not quality.shared_records(graph):
            return []
    missing = quality.readiness_blockers(policy, task, repo)
    if missing:
        return [_action("escalate", tid, b["reason"], to="operator",
                        failure_class="readiness") for b in missing]
    if resolved and resolved.get("state") == "invalid":
        return [_action("escalate", tid, "invalid quality policy", to="operator")]
    if resolved and resolved.get("state") == "absent" and quality.policy_required(graph, resolved):
        return [_action("escalate", tid, "required policy is missing", to="operator")]
    if status in ("blocked", "ready"):
        design_errors = design_guard(graph, task) if design_guard else []
        if design_errors:
            return [_action("wait", tid, " | ".join(design_errors))]
        open_questions, open_tasks = [], []
        questions = {q["id"]: q for q in graph.get("questions") or []
                     if isinstance(q, dict) and q.get("id")}
        for dep in task.get("blocked_by") or []:
            if satisfied(dep, task):
                continue
            (open_questions if dep in questions else open_tasks).append(dep)
        acts = [_action("answer_question", tid,
                        "blocked on decision %s; this is a question for the operator, not a "
                        "code defect" % dep, plan, ["quality", "answer", dep, "--text", "<answer>"],
                        question=dep) for dep in open_questions]
        if open_tasks and not acts:
            acts.append(_action("wait", tid, "waiting for task(s) %s" % ", ".join(open_tasks),
                                waiting_on=open_tasks))
        if not open_questions and not open_tasks:
            if status == "blocked":
                acts.append(_action("transition", tid, "dependencies satisfied", plan,
                                    ["transition", tid, "ready"]))
            else:
                acts.append(_action("start", tid, "ready to start", plan,
                                    ["transition", tid, "in_progress"]))
        return acts
    # Do not plan a review against a recorded tip when the live branch moved.
    branch = task.get("branch")
    if status == "review" and repo and isinstance(branch, str) and branch:
        ref = branch if branch.startswith("refs/heads/") else "refs/heads/" + branch
        head = quality._git_text(repo, ["rev-parse", "--verify", ref + "^{commit}"])
        head = head.strip() if head else None
        if head and head != task.get("tip_sha"):
            return [_action("wait", tid, "record current task tip %s before review" % head)]
    stage = "candidate" if status in ("integrated", "verified") else "task"
    blockers = []
    if opted:
        revision = graph.get("candidate_sha") if stage == "candidate" else None
        blockers = quality.evaluate_checks(graph, policy, resolved, task, stage=stage,
                                           revision=revision, repo=repo)["blockers"]
    if stage == "candidate":
        actions = []
        for b in blockers:
            if b.get("kind") == "command" and b["state"] != "fail":
                argv = ["run-verification", "--candidate", "--candidate-worktree",
                        checkout or repo or ".", "--check-id", b["check"]]
                if (task.get("integration_branch") and task["integration_branch"] !=
                        (graph.get("integration_branch") or "main")):
                    argv = ["run-verification", tid, "--candidate-worktree", checkout or repo or ".",
                            "--criteria", ",".join(b["criteria"]), "--check-id", b["check"]]
                actions.append(_action("candidate_verification", tid, b["reason"], plan, argv,
                                       check=b["check"], state=b["state"], origin=b.get("origin"),
                                       repo=repo))
            else:
                actions.append(_blocker_action(plan, task, b, _budget(task, repair_errors, max_review_rounds)))
        return actions
    if status == "repairing":
        budget = _budget(task, repair_errors, max_review_rounds)
        if budget["exhausted"]:
            return [_action("escalate", tid, "repair budget exhausted: " + "; ".join(budget["errors"]),
                            to="operator", budget=budget)]
        return [_action("repair", tid, "repair in progress", budget=budget)]
    if not task.get("tip_sha") and not (task.get("review") or {}).get("sha"):
        return [_action("wait", tid, "builder has not recorded a tip yet")]
    budget = _budget(task, repair_errors, max_review_rounds)
    acts = [_blocker_action(plan, task, b, budget, repo) for b in blockers]
    if acts:
        return acts
    nxt = NEXT_STATUS.get(status)
    if status == "review":
        tip = task.get("tip_sha")
        review = task.get("review") or {}
        if not tip:
            return [_action("wait", tid, "record the current task tip before review")]
        if review.get("sha") != tip or review.get("verdict") not in ("pass", "fail"):
            state = "stale" if review.get("sha") else "missing"
            return [_action("run_review", tid, "%s task review. Request review of %s" % (state, tip),
                            stage="task", state=state, revision=tip)]
        if review["verdict"] == "fail":
            return [_repair_or_escalate(tid, "task review failed at %s" % tip, budget, None)]
        if not transition_guard:
            return [_action("wait", tid, "integration guard unavailable")]
    if nxt:
        errors = transition_guard(graph, task, nxt, repo) if transition_guard else []
        if errors:
            return [_action("escalate", tid, " | ".join(errors), to="operator", failure_class="transition")]
        return [_action("transition", tid, "all mandatory checks satisfied", plan,
                        ["transition", tid, nxt], repo=repo)]
    return []


def build(graph, policy, resolved, plan, repo, satisfied, repair_errors=None,
          max_review_rounds=None, task_id=None, checkout=None, start_errors=None, transition_guard=None, design_guard=None):
    """Read-only schedule: {"tasks": [...], "actionable": [...], "remaining": bool}."""
    raw_tasks = graph.get("tasks") if isinstance(graph, dict) else None
    tasks = raw_tasks if isinstance(raw_tasks, list) else []
    if not isinstance(graph, dict) or graph.get("tasks") is not tasks:
        graph = dict(graph, tasks=tasks) if isinstance(graph, dict) \
            else {"tasks": tasks}
    opted = quality.opted_in(graph, resolved)
    entries = []
    for task in tasks:
        if not isinstance(task, dict) or not task.get("id") \
                or (task_id and task.get("id") != task_id):
            continue
        acts = plan_task(graph, policy, resolved, task, plan, repo, satisfied,
                         repair_errors, max_review_rounds, opted, checkout, transition_guard, design_guard)
        entries.append({"task": task["id"], "status": task.get("status"), "actions": acts})
    # Simulate the real start guards in stable task order without mutating
    # the caller's graph. Reserve shared artifacts as well as write scopes.
    reserved = dict(graph, tasks=[dict(t) for t in tasks if isinstance(t, dict)])
    by_id = {t["id"]: t for t in reserved["tasks"] if t.get("id")}
    wave, deferred, checks, seen = [], {}, [], set()
    for entry in sorted(entries, key=lambda e: e["task"]):
        tid = entry["task"]
        acts = entry["actions"]
        if any(a["kind"] == "start" for a in acts):
            errors = start_errors(reserved, by_id[tid]) if start_errors else []
            if errors:
                deferred[tid] = errors
            else:
                wave.append(tid)
                by_id[tid]["status"] = "in_progress"
        if any(a["kind"] in ("repair", "escalate") for a in acts):
            continue
        for action in acts:
            if action["kind"] not in ("run_check", "candidate_verification"):
                continue
            key = tuple(action["argv"])
            if key not in seen:
                checks.append(action)
                seen.add(key)
    live = [e["task"] for e in entries if any(a["kind"] not in ("wait", "escalate")
                                              for a in e["actions"])]
    return {"version": 1, "policy_state": (resolved or {}).get("state"), "tasks": entries,
            "parallel": [tid for tid in live if tid not in deferred],
            "start_wave": wave, "deferred": deferred, "checks": checks,
            "operator": [e["task"] for e in entries
                         if any(a["kind"] in ("escalate", "answer_question") for a in e["actions"])],
            "remaining": any(e["actions"] for e in entries)}


def render(result):
    lines = []
    if result["start_wave"]:
        lines.append("Start together: " + ", ".join(result["start_wave"]))
    for entry in result["tasks"]:
        if entry["task"] in result["deferred"]:
            lines.append("%s deferred: %s" % (entry["task"], "; ".join(result["deferred"][entry["task"]])))
            continue
        if not entry["actions"]:
            lines.append("%s (%s): nothing required" % (entry["task"], entry["status"]))
        for act in entry["actions"]:
            lines.append("%s (%s): %s: %s" % (entry["task"], entry["status"], act["kind"],
                                              act["reason"]))
            if act.get("command"):
                lines.append("    %s" % act["command"])
            for sub in act.get("commands") or []:
                lines.append("    %s" % sub["command"])
    return "\n".join(lines)
