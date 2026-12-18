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
    tasks[9]["blocked_by"] = ["T04", "T05", "T06"]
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
                tasks=tasks, runs=runs, lamps=lamps, frontier=["T08", "T09"],
                schedule=dict(start_wave=["T08", "T09"], operator=["T07"], deferred=[], actions=actions),
                questions=[dict(id="Q1", text="Wrap or truncate long lines?", answered=False)],
                mandate=dict(valid=False, note="No live mandate in the example."),
                quality=dict(policy_state="ok", tasks=quality, review_order=list(quality)))


if __name__ == "__main__":
    print(cockpit.render_html(snapshot(), static=True))
