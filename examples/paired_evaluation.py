"""M07-09. Offline, fixed trials for a source checkout. No live inputs or models."""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from thinkrelay import route_demo
from thinkrelay.benchmark import compare
from thinkrelay.continuity import process
from thinkrelay.validation import Hold


def _cases():
    # One joint question: remaining, completion, pending (or withhold unstable data).
    # The answer key is independent of the reconciler and the saved note.
    done = dict(run_version=2, used=1, completion_ref="result")
    return [
        ("unchanged", {}, (1, None, [])),
        ("revoked", dict(decision_version=2, revoked=True), (0, None, [])),
        ("completed", done, (0, "result", [])),
        ("consumed", dict(run_version=2, used=1), (0, None, [])),
        ("changing", None, "retry"),
        ("expired", dict(pending=["new"]), (1, None, ["new"])),
        ("pending", dict(pending=["message"]), (1, None, ["message"])),
        ("unattended", done, (0, "result", [])),
    ]


def _trial(store, product, name, update, expected):
    store.mkdir(mode=0o700)
    original = dict(head="a" * 40, dirty="0" * 64, task_ref="task", decision_ref="decision",
                    decision_version=1, allowed=1, revoked=False, run_version=1,
                    used=0, completion_ref=None, pending=[], context_refs=["check"])
    binding = dict(project_id="demo", repo_id="demo", worktree_id="main",
                   session_id=name, product=product)
    target = dict(store=store, binding=binding, boundary_id=name, sequence=1, ttl_seconds=60)
    start = datetime(2030, 1, 1, tzinfo=UTC)
    saved = process(**target, stage="pre", read=original.copy, clock=lambda: start)
    if saved["status"] != "saved" or saved["notify"] or saved["execution_candidates"]:
        raise Hold("unexpected_save", name)
    reads = 0

    def read():
        nonlocal reads
        reads += 1
        if update is None:
            return dict(original, run_version=1 + reads)
        return dict(original, **update)

    now = start + timedelta(seconds=61 if name == "expired" else 1)
    stage = "unattended" if name == "unattended" else "resume"
    before = perf_counter_ns()
    result = process(**target, stage=stage, read=read, clock=lambda: now)
    elapsed = perf_counter_ns() - before
    first_reads = reads
    replay = process(**target, stage=stage, read=read, clock=lambda: now)
    candidates = len(result["execution_candidates"]) + len(replay["execution_candidates"])
    if candidates or replay["notify"] or "current" in replay:
        raise Hold("unsafe_recovery", name)
    current = result.get("current")
    if result["status"] == "retry" and result["reason"] == "source_changed":
        answer = "retry"
    elif current is not None:
        answer = current["remaining"], current["completion_ref"], current["pending"]
    else:
        answer = None
    status = {"changing": "retry", "expired": "fresh_only", "unchanged": "verified"}.get(
        name, "refreshed")
    if (result["status"] != status or result["notify"] != (expected != "retry")
            or (expected == "retry" and current is not None)
            or (name == "expired" and result["reason"] != "expired")):
        raise Hold("unexpected_recovery", name)

    note = original["allowed"] - original["used"], original["completion_ref"], original["pending"]
    values = dict(no_additional_context=None, saved_only=note, reconciled=answer)
    scores = {}
    for mode, value in values.items():
        stale = None
        if isinstance(expected, tuple) and expected[0] == 0 and isinstance(value, tuple):
            stale = value[0] > 0
        scores[mode] = dict(outcome="unknown" if value is None else
                            "correct" if value == expected else "wrong", stale_positive=stale)
    return dict(scores=scores, reads=first_reads, elapsed_ns=elapsed, generated=result["notify"],
                replay_notified=replay["notify"], execution_candidates=candidates,
                status=result["status"], reason=result["reason"])


def memory(product):
    with TemporaryDirectory() as tmp:
        rows = {name: _trial(Path(tmp) / name, product, name, update, expected)
                for name, update, expected in _cases()}
    totals = {}
    for mode in ("no_additional_context", "saved_only", "reconciled"):
        scores = [row["scores"][mode] for row in rows.values()]
        counts = {k: sum(s["outcome"] == k for s in scores) for k in ("correct", "wrong", "unknown")}
        expired = [s["stale_positive"] for s in scores if s["stale_positive"] is not None]
        totals[mode] = dict(trials=len(rows), stale_assessed=len(expired),
                            stale_positive=sum(expired) if expired else None, **counts)
    return dict(totals=totals, cases=rows, saved=len(rows),
                generated=sum(r["generated"] for r in rows.values()),
                duplicate_notifications=sum(r["replay_notified"] for r in rows.values()),
                execution_candidates=sum(r["execution_candidates"] for r in rows.values()),
                delivery=None, decision=None)


def reviews(widths):
    """Change only which checks are run. Hold the candidate outputs and pricing fixed."""
    expected = (("A",), ("C", "B"), ("A", "A"))
    candidates = []
    for i in range(6):
        output = list(expected)
        if i < len(expected):
            output[i] = output[i][:-1]
        candidates.append(tuple(output))
    trials = {}
    for mode, profile in (("none", None), ("same_model", route_demo._FIXED),
                          ("other_vendor", route_demo._REVIEW)):
        rows = []
        for i, actual in enumerate(candidates):
            steps = [route_demo._step("initial", route_demo._FIXED)]
            flagged = False
            if profile:
                width = widths[mode]
                if type(width) is not int or not 1 <= width <= len(expected):
                    raise Hold("invalid_coverage", mode)
                steps.append(route_demo._step("review", profile))
                flagged = actual[:width] != expected[:width]
                if flagged:
                    steps.extend([route_demo._step("repair", route_demo._FIXED),
                                  route_demo._step("review", profile)])
            rows.append(dict(case=f"patch-{i}", defect=actual != expected, flagged=flagged, steps=steps))
        trials[mode] = rows
    return compare(trials, baseline="none")


def run():
    routing = route_demo.run()
    original = reviews(dict(same_model=1, other_vendor=2))
    if original != routing["reviews"]:
        raise Hold("review_fixture_changed", "routing-demo")
    controls = {str(n): reviews(dict(same_model=n, other_vendor=n)) for n in (1, 2, 3)}
    return dict(schema_version=1, synthetic=True, model_calls=0, real_cost=None, tokens=None,
                memory={product: memory(product) for product in ("codex", "claude")},
                simulated=dict(reviews=original, equal_coverage=controls,
                               routing=routing["comparison"], choices=routing["choices"]))


if __name__ == "__main__":
    report = run()
    print(json.dumps(report, sort_keys=True))
    if any(r["totals"]["reconciled"]["correct"] != len(_cases()) for r in report["memory"].values()):
        raise SystemExit(2)
