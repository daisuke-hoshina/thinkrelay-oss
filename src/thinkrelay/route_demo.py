"""Deterministic replay, not an estimate of provider performance or pricing."""

from contextlib import chdir
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from .benchmark import compare, history_entry
from .control_demo import _member, _registry, _source
from .ledger import Ledger
from .routing import select_route
from .validation import Hold


def _profile(vendor, model, effort):
    return dict(vendor=vendor, model=model, effort=effort)


_FIXED = _profile("North", "standard", "high")
_LOW = _profile("North", "standard", "low")
_MEDIUM = _profile("North", "standard", "medium")
_LIGHT = _profile("West", "small", "low")
_OTHER = _profile("West", "plus", "medium")
_REVIEW = _profile("East", "inspect", "high")
# Relative levels, fictional credits and simulated milliseconds per serial step.
_CATALOG = [(_FIXED, 3, 10, 100), (_LOW, 1, 4, 40), (_MEDIUM, 2, 6, 60),
            (_LIGHT, 1, 1, 12), (_OTHER, 2, 3, 30), (_REVIEW, 3, 2, 25)]
_TASKS = [("filter", 1), ("implement", 2), ("safety", 3)]


def _task(kind, tier):
    return dict(task_id=kind, role="spoke", kind=kind, difficulty=tier, risk=tier)


def _rule(primary, alternatives):
    return dict(requested=primary, alternatives=alternatives, require_observation=True,
                reason="Synthetic policy v1")


def _config():
    policy = dict(roles=dict(spoke=_rule(_FIXED, [_LOW, _MEDIUM, _LIGHT, _OTHER]),
                             reviewer=_rule(_REVIEW, [])), tasks={})
    levels = [dict(p, tier=t) for p, t, _, _ in _CATALOG]
    caps = [dict(p, selectable=True, observable=True, additional_cost=0) for p, *_ in _CATALOG]
    return policy, levels, caps


def _history():
    rows = []
    for kind, level in _TASKS:
        for profile, _, cost, ms in _CATALOG[:-1]:
            for i in range(2):
                # A previous miss excludes West/plus on the implementation task.
                missed = kind == "implement" and profile == _OTHER and i == 1
                rows.append(dict(run_id=f"past-{len(rows)}", role="spoke", kind=kind,
                                 difficulty=level, risk=level, passed=True, missed=missed,
                                 profile=profile, cost=cost + 2, elapsed_ms=ms + 25))
    return rows


def _step(phase, profile):
    _, _, cost, ms = next(row for row in _CATALOG if row[0] == profile)
    return dict(phase=phase, cost=cost, elapsed_ms=ms)


def _trial(case, profile, defect, reviewer, *, retry=False):
    # Each case replays the same three candidate checks. Ground truth is withheld
    # from the reviewer. The review scripts have different, explicit probe sets.
    probes = (("A",), ("C", "B"), ("A", "A"))
    outputs = list(probes)
    if defect is not None:
        outputs[defect] = outputs[defect][:-1]
    steps = [_step("initial", profile)]
    if retry:
        steps.append(_step("retry", profile))
    flagged = False
    if reviewer:
        steps.append(_step("review", reviewer))
        inspected = 2 if reviewer == _REVIEW else 1
        flagged = tuple(outputs[:inspected]) != probes[:inspected]
        if flagged:
            steps.extend([_step("repair", profile), _step("review", reviewer)])
    return dict(case=case, defect=tuple(outputs) != probes, flagged=flagged, steps=steps)


def _reviews():
    return compare({
        mode: [_trial(f"patch-{i}", _FIXED, i if i < 3 else None, reviewer) for i in range(6)]
        for mode, reviewer in (("none", None), ("same_model", _FIXED), ("other_vendor", _REVIEW))
    }, baseline="none")


def _workload(routes):
    cases = []
    for kind, _ in _TASKS:
        profile = routes[kind]["selected"]
        # Frozen held-out outcomes. Never consulted by select_route.
        defect = None
        if kind == "implement":
            defect = 1
        elif kind == "filter" and profile == _LIGHT:
            defect = 2
        cases.append(_trial(kind + "-1", profile, defect, _REVIEW))
        cases.append(_trial(kind + "-2", profile, None, _REVIEW, retry=kind == "safety"))
    return cases


def _dispatch(root, task, route, policy, caps, inputs):
    """Feed the pinned profiles into both existing authorization paths."""
    reg = _registry(root)
    project = reg["projects"]["demo"]
    project["members"]["r"] = _member("r", "reviewer", inspect="src", review="inbox")
    key = task["task_id"]
    # Pin the only allowed reviewer before the worker starts. Propose the
    # reviewer only when the implementation's observed profile is available.
    rules = {key: route["rule"], "review": dict(policy["roles"]["reviewer"], role="reviewer")}
    project["parallel"] = dict(owners={key: "s"}, policy=dict(roles={}, tasks=rules),
                               capabilities=dict(s=caps, r=caps))
    ledger = Ledger(reg, _source("h"), create=True, clock=lambda: datetime(2030, 1, 1, tzinfo=UTC))
    common = dict(schema_version=1, project_id="demo", request_id="trial",
                  sent_at="2030-01-01T00:00:00Z")
    refs = dict(spec_ref="fixture", scope_ref="src", policy_ref="synthetic-v1",
                deadline="2030-01-01T01:00:00Z")
    ledger.receive(dict(common, message_id="request", kind="request", sender="p", recipient="h",
                        reply_to=None, payload=dict(refs, goal_ref="filter", task_ids=[key],
                        review_required=True, criteria_ref="ids", exclusions_ref="offline")), _source("p"))
    ledger.receive(dict(common, message_id="assign", kind="dispatch", sender="h", recipient="s",
                        reply_to="request", task_id=key, dispatch_id="d", attempt=1, owner_generation=1,
                        payload=dict(refs, depends_on=[])), _source("h"))

    def worker(job, selected, folder):
        if selected != _LIGHT or folder != root / "src":
            raise Hold("wrong_selection", "demo")
        return dict(state="reported", artifact_ref="ids", target_sha="b" * 40,
                    evidence_ref="checks", observed=_LIGHT.copy())

    ledger.run_parallel(["d"], {"s": worker})
    record = ledger.profile("d")
    reviewer = dict(task, task_id="review", role="reviewer", session="demo-r", risk=3)
    check = select_route(policy, caps, task=reviewer, separation="vendor",
                         implementers=[dict(session="demo-s", observed=record["observed"])], **inputs)
    if check["selected"] != rules["review"]["requested"]:
        raise Hold("changed_profile", "trial")
    snapshot = dict(base_sha="a" * 40, target_sha="b" * 40, spec_ref="fixture",
                    evidence_ref="checks", conditions_ref="synthetic")
    review_id = ledger.pin_review("trial", snapshot, reviewer_id="r", additional_cost=0,
                                  separation="vendor")
    ledger.receive_review("trial", _source("r"), review_id=review_id, snapshot=snapshot,
                          message_id="verdict", verdict="pass", evidence_ref="review-check",
                          findings=[], observed=_REVIEW.copy())
    ledger.verify("d", artifact_ref="ids", target_sha="b" * 40, tests_ref="checks", review_ref=review_id)
    if not ledger.status("trial")["complete"]:
        raise Hold("incomplete", "trial")
    reviewed = ledger.review_history("trial")[0]["profile"]
    # A separate, clean calibration case, not one of the paired comparison cases.
    entry = history_entry(task, record, run_id="calibration", passed=True, missed=False,
                          cost=3, elapsed_ms=37)
    # Feed the confirmed observation back into a new proposal, keeping the
    # workload used to score the original policy strictly out of its inputs.
    later = dict(inputs, history=[*inputs["history"], entry])
    updated = select_route(policy, caps, task=task, **later)
    return dict(implementation=entry["profile"], reviewer=reviewed["observed"],
                samples_before=route["samples"], samples_after=updated["samples"],
                verification=record["observation_status"], review=reviewed["observation_status"])


def run():
    policy, levels, caps = _config()
    inputs = dict(levels=levels, history=_history())
    plans, cases = {}, {}
    for mode in ("fixed", "effort", "adaptive"):
        plans[mode] = {kind: select_route(policy, caps, task=_task(kind, tier), mode=mode, **inputs)
                       for kind, tier in _TASKS}
        cases[mode] = _workload(plans[mode])
    task = _task("filter", 1)
    proposed = plans["adaptive"]["filter"]
    with TemporaryDirectory() as folder, chdir(folder):
        ledger = _dispatch(Path.cwd(), task, proposed, policy, caps, inputs)
    failed = cases["adaptive"][0]
    if not failed["defect"] or failed["flagged"]:
        raise Hold("unexpected_demo_outcome", "trial")
    miss = dict(run_id="next-example", role=task["role"], kind=task["kind"],
                difficulty=task["difficulty"], risk=task["risk"], profile=_LIGHT.copy(),
                passed=True, missed=True, cost=3, elapsed_ms=37)
    updated = select_route(policy, caps, task=task, levels=levels, history=[*inputs["history"], miss])
    return dict(synthetic=True, policy_ref="synthetic-v1", ledger=ledger,
                after_miss=updated["selected"],
                choices={mode: {kind: route["selected"] for kind, route in routes.items()}
                         for mode, routes in plans.items()},
                comparison=compare(cases, baseline="fixed"), reviews=_reviews())
