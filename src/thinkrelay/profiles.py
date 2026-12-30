"""Resolve trusted, task-specific model settings without contacting a provider."""

import re

from .core import OPERATIONS
from .observation import observation_scope
from .validation import Hold, fields, identifier

_KEYS = ("vendor", "model", "effort")


def _valid_label(value):
    # Model names may be namespaced. They are data, never command arguments or paths.
    return (isinstance(value, str) and value != "unknown"
            and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./:-]{0,127}", value) is not None)


def _key(profile, ref):
    if not all(_valid_label(profile[k]) for k in _KEYS):
        raise Hold("invalid_profile", ref)
    return tuple(profile[k] for k in _KEYS)


def _capabilities(entries):
    ref = "capabilities"
    if not isinstance(entries, list):
        raise Hold("invalid_capabilities", ref)
    index = {}
    for item in entries:
        fields(item, ref, *_KEYS, "selectable", "observable", "additional_cost")
        key = _key(item, ref)
        if key in index:
            raise Hold("ambiguous_capability", ref)
        index[key] = item
    return index


def _blocked(item, required):
    if item is None:
        return "unavailable"
    if item["selectable"] is not True:
        return "not_selectable"
    cost = item["additional_cost"]
    if type(cost) is not int or cost != 0:
        return "cost_unverified"
    if required and item["observable"] is not True:
        return "not_observable"
    return None


def require_free_candidates(entries):
    """選択ルールなしで費用を保証できるのは、選択可能な全候補が追加費用ゼロのときだけ。"""
    available = [item for item in _capabilities(entries).values() if item["selectable"] is True]
    if not available or any(_blocked(item, False) for item in available):
        raise Hold("cost_unverified", "capabilities")


def select_profile(policy, capabilities, *, role, task_id):
    """Select the first explicitly authorized, usable profile in policy order.

    A task override is a complete rule, scoped to its role (Spoke by default).
    A blocked override never falls through to a broader role default.
    """
    fields(policy, "policy", "roles", "tasks")
    roles, tasks = policy["roles"], policy["tasks"]
    if (not identifier(role) or role not in OPERATIONS or not identifier(task_id)
            or not isinstance(roles, dict) or not isinstance(tasks, dict)):
        raise Hold("invalid_policy", "policy")
    rule = roles.get(role)
    source = "role"
    if task_id in tasks:
        override = tasks[task_id]
        if not isinstance(override, dict):
            raise Hold("invalid_rule", "policy.tasks")
        owner = override.get("role", "spoke")
        if not identifier(owner) or owner not in OPERATIONS:
            raise Hold("invalid_role", "policy.tasks")
        if role == owner:
            rule = {k: v for k, v in override.items() if k != "role"}
            source = "task"
    if rule is None:
        raise Hold("profile_not_configured", "policy")
    fields(rule, "rule", "requested", "reason", "alternatives", "require_observation")
    reason, required = rule["reason"], rule["require_observation"]
    if (not isinstance(reason, str) or not reason.strip() or not reason.isprintable()
            or len(reason) > 256 or type(required) is not bool
            or not isinstance(rule["alternatives"], list)):
        raise Hold("invalid_rule", "rule")
    choices = [rule["requested"], *rule["alternatives"]]
    order = []
    for choice in choices:
        fields(choice, "profile", *_KEYS)
        order.append(_key(choice, "profile"))
    if len(set(order)) != len(order):
        raise Hold("duplicate_choice", "rule.alternatives")

    available = _capabilities(capabilities)
    primary_block = _blocked(available.get(order[0]), required)
    for key, choice in zip(order, choices):
        if _blocked(available.get(key), required) is None:
            return dict(requested=dict(choices[0]), selected=dict(choice), reason=reason,
                        selection_reason=primary_block or "as_requested", source=source,
                        require_observation=required, additional_cost=0)
    refusal = Hold(primary_block, "rule.requested", "capabilities")
    refusal.profile = dict(requested=dict(choices[0]), selected=None, reason=reason,
                           selection_reason=primary_block, source=source,
                           require_observation=required, additional_cost=None)
    raise refusal


def observed_values(observed):
    evidence = observed if isinstance(observed, dict) else {}
    return {k: evidence[k] if _valid_label(evidence.get(k)) else "unknown" for k in _KEYS}


def observe_profile(selection, observed):
    """Compare only adapter-supplied evidence with the selected profile."""
    actual = observed_values(observed)
    if any(v != "unknown" and v != selection["selected"][k] for k, v in actual.items()):
        status = "mismatch"
    elif "unknown" in actual.values():
        status = "unverified" if selection["require_observation"] else "unknown"
    else:
        status = "matched"
    return {"observed": actual, "observation_status": status}


def confirm_observation(selected, *, run_id, begin_ns, end_ns, records, minimum):
    """Validate trusted adapter records before passing observed values to the ledger.

    The caller supplies the expected run, bounds, selected profile and minimum
    independently of the records. Keep the evidence in the private run store.
    No authorization or ledger change is implied.
    """
    if minimum not in ("thread", "request"):
        raise Hold("invalid_observation_scope", "minimum")
    fields(selected, "selected", *_KEYS)
    _key(selected, "selected")
    scope = observation_scope(run_id, begin_ns, end_ns, records)
    if scope == "unverified":
        raise Hold("unconfirmed_observation", "records")
    selection = dict(selected=selected, require_observation=True)
    comparison = observe_profile(selection, records[0])
    if comparison["observation_status"] != "matched":
        raise Hold("unconfirmed_profile", "records")
    if minimum == "request" and scope != "request":
        raise Hold("insufficient_observation_scope", "records")
    return dict(**comparison, run_id=run_id, scope=scope, minimum=minimum,
                begin_ns=begin_ns, end_ns=end_ns,
                samples=[{"source": r["source"], "at_ns": r["at_ns"]} for r in records])
