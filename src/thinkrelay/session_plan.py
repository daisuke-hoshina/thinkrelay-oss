"""接続・再接続の判定だけを行う。登録・送信・入出力はしない。"""

_OPERATIONS = ("prepare", "reconnect")
_STATES = ("missing", "prepared", "connected", "ended", "unknown")


def _is_choice(value: object, choices: tuple[str, ...]) -> bool:
    return type(value) is str and value in choices


def plan_session(
    *,
    operation: str,
    project_match: bool,
    stopped: bool,
    owner_match: bool,
    verified: bool,
    state: str,
    outstanding: int,
) -> str:
    """次に取るべき対応を短いコード文字列で返す。"""
    flags = (project_match, stopped, owner_match, verified)
    valid = (
        _is_choice(operation, _OPERATIONS)
        and _is_choice(state, _STATES)
        and all(type(flag) is bool for flag in flags)
        and type(outstanding) is int
        and outstanding >= 0
    )
    if not valid:
        raise ValueError("invalid session plan input")

    if not project_match:
        return "project_mismatch"
    if stopped:
        return "project_stopped"
    if not owner_match:
        return "owner_mismatch"
    if not verified or state == "unknown":
        return "unverified"
    if outstanding >= 1:
        return "reconcile_first"

    preparing = operation == "prepare"
    if state == "missing":
        return "create" if preparing else "no_previous_session"
    if state == "prepared":
        return "reuse_invitation"
    if state == "connected":
        return "reuse_connection"
    return "reconnect_required" if preparing else "replace_expired"
