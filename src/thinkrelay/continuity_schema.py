"""記憶継承の入出力を検証する。エラーには原文や入力値を含めない。"""

import re

from .validation import Hold, identifier


MAX_INTEGER = 2**63 - 1


def _integer(value, minimum):
    return type(value) is int and minimum <= value <= MAX_INTEGER


def _identifiers(values):
    return (type(values) is list and len(values) <= 256
            and all(map(identifier, values)) and len(values) == len(set(values)))


def validate_binding(binding, boundary_id):
    keys = {"project_id", "repo_id", "worktree_id", "session_id", "product"}
    if (type(binding) is not dict or binding.keys() != keys
            or not all(map(identifier, binding.values())) or not identifier(boundary_id)
            or binding["product"] not in ("codex", "claude")):
        raise Hold("invalid_binding", "continuity.binding")


def validate_current(current):
    keys = {"head", "dirty", "decision_ref", "task_ref", "decision_version", "allowed",
            "revoked", "run_version", "used", "completion_ref", "pending", "context_refs"}
    if (type(current) is not dict or current.keys() != keys
            or not isinstance(current["head"], str) or not re.fullmatch("[0-9a-f]{40}", current["head"])
            or not isinstance(current["dirty"], str) or not re.fullmatch("[0-9a-f]{64}", current["dirty"])
            or not identifier(current["decision_ref"]) or not identifier(current["task_ref"])
            or not _integer(current["decision_version"], 1) or not _integer(current["run_version"], 1)
            or not _integer(current["allowed"], 0) or not _integer(current["used"], 0)
            or type(current["revoked"]) is not bool
            or (current["completion_ref"] is not None and not identifier(current["completion_ref"]))
            or not _identifiers(current["pending"]) or not _identifiers(current["context_refs"])):
        raise Hold("invalid_current", "continuity.current")
    if current["used"] > current["allowed"]:
        raise Hold("inconsistent_usage", "continuity.current")
