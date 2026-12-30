"""許可された候補と観測済みの実績から、依頼前に固定する設定を一つ提案する。"""

from collections import defaultdict
from fractions import Fraction

from . import profiles
from .validation import Deny, Hold, fields, identifier, identifiers


_CONDITIONS = ("role", "kind", "difficulty", "risk")


def _level(value, ref):
    if type(value) is not int or not 1 <= value <= 3:
        raise Hold("invalid_level", ref)
    return value


def _conditions(item, ref):
    if item["role"] not in ("spoke", "reviewer") or not identifier(item["kind"]):
        raise Hold("invalid_conditions", ref)
    for key in ("difficulty", "risk"):
        _level(item[key], ref)
    return tuple(item[k] for k in _CONDITIONS)


def _profile(value, ref):
    fields(value, ref, *profiles._KEYS)
    return profiles._key(value, ref)


def _separation(task, separation, implementers):
    if separation not in ("session", "model", "vendor"):
        raise Hold("invalid_separation", "separation")
    reviewer = isinstance(task, dict) and task.get("role") == "reviewer"
    extra = ("session",) if reviewer else ()
    fields(task, "task", "task_id", *_CONDITIONS, *extra)
    identifiers(task, "task", "task_id", *extra)
    if not reviewer:
        if implementers is not None or separation != "session":
            raise Hold("unexpected_separation", "task")
        return set()
    if task["task_id"] != "review" or not isinstance(implementers, list) or not implementers:
        raise Hold("invalid_review", "task", "implementers")
    excluded = set()
    for attempt in implementers:
        fields(attempt, "implementers", "session", "observed")
        identifiers(attempt, "implementers", "session")
        if task["session"] == attempt["session"]:
            raise Deny("self_review", "implementers")
        observed = attempt["observed"]
        if observed is not None:
            _profile(observed, "implementers.observed")
        if separation != "session":
            if observed is None:
                raise Hold("unconfirmed_profile", "implementers.observed")
            excluded.add(observed[separation])
    return excluded


def _tiers(levels):
    if not isinstance(levels, list):
        raise Hold("invalid_levels", "levels")
    tiers = {}
    for item in levels:
        fields(item, "levels", *profiles._KEYS, "tier")
        key = profiles._key(item, "levels")
        if key in tiers:
            raise Hold("ambiguous_level", "levels")
        tiers[key] = _level(item["tier"], "levels.tier")
    return tiers


def _evidence(history, conditions):
    if not isinstance(history, list):
        raise Hold("invalid_history", "history")
    seen, rows, ignored = set(), defaultdict(list), 0
    for row in history:
        fields(row, "history", *_CONDITIONS, "run_id", "profile", "passed", "missed", "cost", "elapsed_ms")
        identifiers(row, "history", "run_id")
        if row["run_id"] in seen:
            raise Hold("duplicate_run", "history.run_id")
        seen.add(row["run_id"])
        comparable = _conditions(row, "history") == conditions
        if any(type(row[k]) is not bool for k in ("passed", "missed")):
            raise Hold("invalid_outcome", "history")
        for k in ("cost", "elapsed_ms"):
            if row[k] is not None and (type(row[k]) is not int or not 0 <= row[k] <= 2**63 - 1):
                raise Hold("invalid_measurement", "history." + k)
        if row["profile"] is None:
            ignored += 1
        else:
            key = _profile(row["profile"], "history.profile")
            if comparable:
                rows[key].append(row)
    return rows, ignored


def _statistics(choice, tier, rows):
    def total(field):
        if not rows or any(row[field] is None for row in rows):
            return None
        return sum(row[field] for row in rows)

    return dict(profile=dict(choice), tier=tier, samples=len(rows),
                passed=sum(row["passed"] for row in rows), missed=sum(row["missed"] for row in rows),
                cost=total("cost"), elapsed_ms=total("elapsed_ms"))


def _exclude(candidate, mode, requested, minimum, separation, excluded):
    choice = candidate["profile"]
    if separation != "session" and choice[separation] in excluded:
        return "insufficient_separation"
    if mode == "fixed":
        return None if choice == requested else "not_requested"
    if mode == "effort" and any(choice[k] != requested[k] for k in ("vendor", "model")):
        return "different_model"
    if candidate["tier"] < minimum:
        return "insufficient_tier"
    if candidate["missed"]:
        return "severe_miss"
    n = candidate["samples"]
    if n >= 2 and 4 * candidate["passed"] < 3 * n:
        return "low_pass_rate"
    return None


def _rank(candidate):
    """実績が十分な候補同士では平均を分数で比較する。同点なら元の規則順。"""
    n = candidate["samples"]
    if n < 2:
        return (1, candidate["tier"])

    def mean(total):
        return (1,) if total is None else (0, Fraction(total, n))

    return (0, candidate["tier"], -Fraction(candidate["passed"], n),
            mean(candidate["cost"]), mean(candidate["elapsed_ms"]))


def select_route(policy, capabilities, *, task, levels, history, mode="adaptive",
                 separation="session", implementers=None):
    """返した rule を当該タスクに固定する。実際の委任時にも能力と権限を再検査する。"""
    if mode not in ("fixed", "effort", "adaptive"):
        raise Hold("invalid_mode", "mode")
    excluded = _separation(task, separation, implementers)
    conditions = _conditions(task, "task")
    role, task_id = task["role"], task["task_id"]
    # M02 の検査を通った有効な規則だけを使い、役割の既定と個別設定を混ぜない。
    base = profiles.select_profile(policy, capabilities, role=role, task_id=task_id)
    rule = policy["tasks"][task_id] if base["source"] == "task" else policy["roles"][role]
    requested = base["requested"]
    required = base["require_observation"] or separation != "session"
    available = profiles._capabilities(capabilities)
    tiers = _tiers(levels)
    minimum = max(task["risk"], task["difficulty"])
    rows, ignored = _evidence(history, conditions)
    candidates = []
    for choice in (requested, *rule["alternatives"]):
        key = profiles._key(choice, "profile")
        if key not in tiers:
            raise Hold("missing_level", "levels")
        candidate = _statistics(choice, tiers[key], rows[key])
        candidate["excluded"] = (profiles._blocked(available.get(key), required) or
                                 _exclude(candidate, mode, requested, minimum, separation, excluded))
        candidates.append(candidate)
    eligible = [c for c in candidates if not c["excluded"]]
    if not eligible:
        raise Hold("no_eligible_profile", "rule", "capabilities", "levels", "history")
    winner = min(eligible, key=_rank)
    if mode == "fixed":
        basis, why = "fixed", "指定した設定だけを比較に使用"
    elif winner["samples"] < 2:
        basis, why = "cold_start", "実績が2件未満のため条件を満たす最低の段階と規則順で選択"
    else:
        basis, why = "evidence", "同条件の実績が2件以上あり、段階、初回合格率、平均費用、平均時間、規則順で選択"
    reason = f"{mode} {why}"
    pinned = dict(role=role, requested=winner["profile"].copy(), alternatives=[],
                  reason=reason, require_observation=required)
    return dict(mode=mode, requested=requested, selected=winner["profile"].copy(), rule=pinned,
                reason=reason, samples=winner["samples"], ignored=ignored, tier=winner["tier"],
                policy_reason=base["reason"], source=base["source"], basis=basis, candidates=candidates)
