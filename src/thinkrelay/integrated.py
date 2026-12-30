"""Run the fixed synthetic workload in temporary projects. No live inputs."""

from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from . import control_demo, demo, resume_demo, route_demo
from .evaluation import project
from .shadow import evaluate
from .validation import Hold


def _check(value):
    if not value:
        raise Hold("unexpected_benchmark_outcome", "benchmark")


def _collaboration(pending):
    with TemporaryDirectory() as tmp:
        data = demo.run(Path(tmp).resolve() / "trial", pending=pending)
    reviews = data["reviews"]
    frame = project(data, sequence=1, review=reviews[-1] if reviews else None)
    trace = dict(schema_version=1, frames=[frame])
    nominal = evaluate(trace)
    strict = evaluate(trace, strict=True)
    _check(not nominal["differences"] and not strict["optimistic"])
    _check(data["complete"] == (not pending) and data["reports"] == int(not pending))
    _check(not data["merge_authorized"] and not data["push_authorized"])
    _check(data["launches"] == {"aggregate": int(not pending), "tests": 1})
    if pending:
        _check(data["uncollected"] == ["aggregate"] and not reviews)
    else:
        _check(data["verdicts"] == ["reject", "pass"] and data["matched"] and data["overlap"])
        _check(data["checked_cases"] == 18 and data["failed_job_ids"] == ["C", "B"])
        _check(strict["differences"] == 1 and strict["frames"][0]["reasons"] == ["observation_unconfirmed"])
    return dict(launches=sum(data["launches"].values()), reports=data["reports"],
                checked=data["checked_cases"], uncollected=len(data["uncollected"]),
                revisions=data["verdicts"].count("reject"), differences=nominal["differences"],
                strict_differences=strict["differences"], complete=data["complete"])


def _continuity(product):
    case = resume_demo.run(product=product)
    score = resume_demo.run(product=product, compare=True)["scores"]["reconciled"]
    _check(case["generated"] == case["emitted"] == 1 and not case["duplicate_notified"])
    _check(case["remaining"] == 0 and not case["execution_candidates"])
    _check(score["correct"] == score["trials"] == 6 and score["stale_positive"] == 0)
    return dict(correct=score["correct"], emitted=case["emitted"], delivery=case["delivery"])


def _governance():
    case = control_demo.run()
    _check(case["race"]["launches"] == 1 and case["race"]["remaining"] == 0)
    _check(case["lost_reply"]["after"] == "verified" and case["lost_reply"]["launches"] == 1)
    _check(case["disputed_cost"]["blocked"] == "cost_exceeded" and not case["unexpected_launches"])
    return dict(race_starts=case["race"]["launches"], lost_reply_starts=case["lost_reply"]["launches"],
                blocked=len(case["blocked"]), unexpected=case["unexpected_launches"])


def _routing():
    case = route_demo.run()
    _check(case["ledger"]["verification"] == case["ledger"]["review"] == "matched")
    _check(case["comparison"]["adaptive"]["quality_gate"] == "more_misses")
    _check(case["ledger"]["samples_after"] == case["ledger"]["samples_before"] + 1)
    return dict(comparisons=len(case["comparison"]),
                rejected=case["comparison"]["adaptive"]["quality_gate"])


def run():
    """Serial elapsed times are for the local harness, never provider timings."""
    results = {}
    for name, scenario, args in [
        ("collaboration", _collaboration, (False,)),
        ("pending", _collaboration, (True,)),
        ("codex", _continuity, ("codex",)),
        ("claude", _continuity, ("claude",)),
        ("governance", _governance, ()),
        ("routing", _routing, ()),
    ]:
        start = perf_counter_ns()
        results[name] = dict(scenario(*args), elapsed_ms=(perf_counter_ns() - start) // 1_000_000)
    return dict(schema_version=1, synthetic=True, scenarios=results)
