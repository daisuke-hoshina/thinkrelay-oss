"""Hub session readiness diagnosis.

Diagnostic only: no result authorizes execution or sending.
"""

_CONNECTIONS = frozenset({"missing", "joining", "paired", "ended", "unknown"})
_LISTENERS = frozenset({"waiting", "idle", "legacy_wait", "inactive", "unknown"})
_UNPAIRED_RESULTS = {
    "missing": "start_hub",
    "joining": "finish_pairing",
    "ended": "reconnect",
    "unknown": "unverified",
}


def _require_bool(name: str, value: object) -> None:
    if type(value) is not bool:
        raise ValueError(f"{name} must be a bool")


def _require_choice(name: str, value: object, allowed: frozenset[str]) -> None:
    # Exact type check first: unhashable values never reach the set lookup.
    if type(value) is not str or value not in allowed:
        raise ValueError(f"{name} is not a supported value")


def assess_session(
    *,
    project_match: bool,
    stopped: bool,
    connection: str,
    listener: str,
    outstanding: int,
    tp_approval: bool,
) -> str:
    """Return a short diagnostic code for the current session."""
    _require_bool("project_match", project_match)
    _require_bool("stopped", stopped)
    _require_bool("tp_approval", tp_approval)
    _require_choice("connection", connection, _CONNECTIONS)
    _require_choice("listener", listener, _LISTENERS)
    if type(outstanding) is not int or outstanding < 0:
        raise ValueError("outstanding must be a non-negative int")

    if not project_match:
        return "project_mismatch"
    if stopped:
        return "project_stopped"
    if outstanding > 0:
        return "reconcile_first"
    if connection != "paired":
        return _UNPAIRED_RESULTS[connection]
    if listener in ("inactive", "unknown"):
        return "unverified"
    if not tp_approval:
        return "approval_not_enabled"
    if listener == "legacy_wait":
        return "switching"
    if listener == "idle":
        return "check_listener"
    return "ready_for_approval"
