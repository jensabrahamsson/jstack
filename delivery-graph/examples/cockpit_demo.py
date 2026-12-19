"""Write an animated, offline Cockpit example using only fictional data."""

import datetime
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cockpit


def snapshot():
    now = datetime.datetime(2026, 12, 18, 12, 30, tzinfo=datetime.timezone.utc)
    titles = ["Capture parser fixtures", "Normalize whitespace", "Define output contract",
              "Align numeric columns", "Preserve escaped pipes", "Review parser changes",
              "Choose overflow behavior", "Add keyboard shortcuts", "Update the style guide",
              "Verify the combined formatter"]
    states = ["done"] * 3 + ["in_progress"] * 2 + ["review", "blocked", "ready", "ready", "blocked"]
    tasks = [dict(id="T%02d" % (i + 1), title=title, status=states[i], scope=["part-%d" % i],
                  gate="unknown", blocked_by=[], branch="feature/part-%d" % i, traces_to=["R1"])
             for i, title in enumerate(titles)]
    tasks[6]["blocked_by"] = ["Q1"]
    # Fictional evidence records (all SHAs and hashes are made up).
    shas = [("3f9a1c2", "a41d7e0"), ("8be04d5", "c92f6b3"), ("5c71e8a", "e07b3d9")]
    for i, (tip, landed) in enumerate(shas):
        cmd = ("python -m pytest tests/test_parser.py", "python -m pytest tests/test_whitespace.py",
               "python -m pytest tests/test_contract.py")[i]
        tasks[i]["review"] = dict(verdict="approve", sha=tip, reviewer="Model C")
        tasks[i]["real_tip"] = tip
        tasks[i]["verifications"] = [dict(kind="command", attested=False, command=cmd, result="pass",
                                          revision=tip, criteria=["R1"], environment="local, Python 3.12",
                                          exit_code=0, output_sha256=("7c1e9a04b2d86f35e1a97c40d3b58f26a09e1c7d4b3f8a52c6e0d91b7f4a3e68", "2fb84e19a6c05d73b8e2f1049ac6d37e5b90a8c1f2e4d6b7039a5c8e1d2f4b60", "e91d3a7c50b4f862a1d9c3e75b08f4a62d1c7e9b3a5f0d84c6b2e1a97f3d5c08")[i])]
        tasks[i]["landed"] = dict(tip_sha=tip, landing_sha=landed)
    tasks[5]["review"] = dict(verdict="request changes", sha="b60c2f4", reviewer="Model C")
    tasks[5]["real_tip"] = "b60c2f4"
    tasks[5]["verifications"] = [dict(kind="command", attested=False, command="python -m pytest tests/test_pipes.py",
                                      result="fail", revision="b60c2f4", criteria=["R1"],
                                      environment="local, Python 3.12", exit_code=1, output_sha256="5a03c8e1f7b2d94a6e0c3b58d1f7a92e4c6b0d83a5e1f9c27b4d6a08e3c5f1b9")]
    tasks[5]["repair"] = dict(max_attempts=3, attempts=[dict(n=1, result="fail")])
    tasks[9]["blocked_by"] = ["T04", "T05", "T06"]
    timeline = [dict(at="2026-12-18T11:20", kind="ok", text="T03 landed on int/formatter (5c71e8a -> e07b3d9)"),
                dict(at="2026-12-18T11:48", kind="red", text="T06 verification failed on b60c2f4; repair attempt 1 started"),
                dict(at="2026-12-18T12:10", kind="amber", text="Q1 raised: wrap or truncate long lines? Waiting for a decision"),
                dict(at="2026-12-18T12:30", kind="cyan", text="Heartbeat tick: 3 agents live, 2 tasks ready")]
    actions = {"T07": [{"kind": "answer_question", "question": "Q1"}],
               "T10": [{"kind": "wait", "waiting_on": tasks[9]["blocked_by"]}]}
    for tid in ("T08", "T09"):
        actions[tid] = [{"kind": "start"}]
    runs = []
    for i, (role, minutes, ended) in enumerate([("builder", 18, 0), ("builder", 11, 0),
                                              ("reviewer", 6, 0), ("planner", 24, 19)]):
        tid = ("T04", "T05", "T06", "T03")[i]
        runs.append(dict(role=role, task=tid, run_id="run-%d" % i, vendor="example",
                         profile="review" if role == "reviewer" else "build",
                         model_observed="Model %s" % "ABCA"[i], runtime_seconds=(minutes-ended)*60,
                         status="finished" if ended else "running", liveness="dead" if ended else "live",
                         started_at=(now - datetime.timedelta(minutes=minutes)).isoformat(),
                         ended_at=(now - datetime.timedelta(minutes=ended)).isoformat() if ended else None))
    lamps = [dict(label="Decisions", level="amber", detail="Q1 needs a human decision."),
             dict(label="Quota", level="unknown", detail="No account connected.")]
    quality = {}
    for t in tasks:
        review = t["id"] == "T06"
        signals = dict(failed_checks=0, failed_verifications=int(review), repairs=int(review),
                       review_rounds=int(review))
        quality[t["id"]] = dict(summary="Review pending" if review else "No quality blocker",
                                next="Complete review" if review else "None", checks=[],
                                failed_verifications=int(review), repair_attempts=int(review),
                                review_rounds=int(review), risk=dict(signals=signals, score=4 if review else 0,
                                                                     priority="high" if review else "low"))
    return dict(demo=True, generated_at=now.isoformat(), poll_seconds=120,
                project=dict(name="Markdown formatter", integration_branch="int/formatter",
                             repo_head_short="d83b6fa", plan_path="ops/PLAN.md"),
                tasks=tasks, timeline=timeline, runs=runs, lamps=lamps, frontier=["T08", "T09"],
                schedule=dict(start_wave=["T08", "T09"], operator=["T07"], deferred=[], actions=actions),
                questions=[dict(id="Q1", text="Wrap or truncate long lines?", answered=False)],
                mandate=dict(valid=False, note="No live mandate in the example."),
                quality=dict(policy_state="ok", tasks=quality, review_order=list(quality)))


if __name__ == "__main__":
    print(cockpit.render_html(snapshot(), static=True))
