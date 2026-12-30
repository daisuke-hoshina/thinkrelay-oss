"""Paired, serial routing trials. Inputs are independently checked by the caller."""

from .profiles import observe_profile
from .validation import Hold, fields, identifier


def _sum(values):
    # A missing charge in any phase makes the whole total unknown.
    amounts = list(values)
    if any(v is not None and (type(v) is not int or v < 0 or v >= 2**63) for v in amounts):
        raise Hold("invalid_measurement", "trial")
    return None if None in amounts else sum(amounts)


def _rate(n, d):
    return n / d if d else None


def history_entry(task, record, *, run_id, passed, missed, cost, elapsed_ms):
    """Join one ledger.profile() or review profile to its operator-verified outcome.

    Unmeasured, conflicting and partially observed profiles never train a candidate.
    The run ID and context come from the same trusted trial manifest.
    """
    if not isinstance(record, dict) or not isinstance(task, dict):
        raise Hold("invalid_history", "record")
    profile = None
    if record.get("observation_status") == "matched":
        fields(record.get("selected"), "selected", "vendor", "model", "effort")
        result = observe_profile(dict(record, require_observation=True), record.get("observed"))
        if result["observation_status"] != "matched":
            raise Hold("unconfirmed_profile", "observed")
        profile = result["observed"]
    if not identifier(run_id) or type(passed) is not bool or type(missed) is not bool:
        raise Hold("invalid_history", "trial")
    return dict(run_id=run_id, profile=profile, passed=passed, missed=missed,
                cost=_sum([cost]), elapsed_ms=_sum([elapsed_ms]),
                **{k: task.get(k) for k in ("role", "kind", "difficulty", "risk")})


def _score(cases):
    if type(cases) is not list or not cases:
        raise Hold("missing_trials", "cases")
    ids = set()
    positive = hits = false_alarms = passed = 0
    phases = {name: [] for name in ("initial", "retry", "review", "repair")}
    for row in cases:
        fields(row, "trial", "case", "defect", "flagged", "steps")
        key, defect, flagged = row["case"], row["defect"], row["flagged"]
        if not identifier(key) or key in ids:
            raise Hold("invalid_case", "trial.case")
        ids.add(key)
        if type(defect) is not bool or type(flagged) is not bool:
            raise Hold("unknown_quality", "trial")
        steps = row["steps"]
        if not isinstance(steps, list) or not steps:
            raise Hold("missing_steps", "trial")
        for index, step in enumerate(steps):
            fields(step, "step", "phase", "cost", "elapsed_ms")
            name = step["phase"]
            if not isinstance(name, str) or name not in phases or (name == "initial") != (index == 0):
                raise Hold("invalid_phase", "step.phase")
            phases[name].append(step)
        positive += defect
        hits += defect and flagged
        false_alarms += flagged and not defect
        passed += not defect and not flagged and all(s["phase"] == "review" for s in steps[1:])

    def total(rows, field):
        return _sum(step[field] for step in rows)

    count = len(ids)
    steps = [s for group in phases.values() for s in group]
    breakdown = {k: dict(count=len(v), cost=total(v, "cost"), elapsed_ms=total(v, "elapsed_ms"))
                 for k, v in phases.items()}
    return ids, dict(trials=count, defects=positive, detected=hits, missed=positive - hits,
                     detection_rate=_rate(hits, positive), miss_rate=_rate(positive - hits, positive),
                     false_alarms=false_alarms, false_positive_rate=_rate(false_alarms, count - positive),
                     first_pass=passed, first_pass_rate=_rate(passed, count), phases=breakdown,
                     cost=total(steps, "cost"), elapsed_ms=total(steps, "elapsed_ms"))


def compare(trials, *, baseline):
    """Require exactly the same case IDs. Never select or launch a winning policy."""
    if (not isinstance(trials, dict) or len(trials) < 2 or not all(map(identifier, trials))
            or not identifier(baseline) or baseline not in trials):
        raise Hold("invalid_comparison", "trials")
    scores = {}
    reference, base = _score(trials[baseline])
    for mode, cases in trials.items():
        ids, score = _score(cases)
        if ids != reference:
            raise Hold("unpaired_trials", "cases")
        # Compare absolute counts for the same workload. Defect counts can vary by implementation.
        if score["missed"] > base["missed"]:
            gate = "more_misses"
        elif score["false_alarms"] > base["false_alarms"] or score["first_pass"] < base["first_pass"]:
            gate = "quality_regression"
        elif any(s[k] is None for s in (base, score) for k in ("cost", "elapsed_ms")):
            gate = "incomplete"
        else:
            gate = "comparable"
        scores[mode] = dict(score, quality_gate=gate)
    return scores
