"""終了した担当への不要な停止操作を防ぐ純粋な判定。"""

__all__ = ["stop_action"]


def stop_action(*, state: str, stop_sent: bool) -> str:
    """次に取るべき停止動作の種別を返す。停止自体は行わない。"""
    if type(state) is not str:
        raise ValueError("state must be a built-in str")
    if type(stop_sent) is not bool:
        raise ValueError("stop_sent must be a built-in bool")

    if state == "ended":
        return "skip_ended"
    if state == "not_started":
        return "reconcile_first" if stop_sent else "skip_unstarted"
    if state == "running":
        return "await_exit" if stop_sent else "stop_once"
    if state in ("unknown", "absent"):
        # 対象なしは終了の証拠ではないため、照合に回す。
        return "reconcile_first"
    raise ValueError("state is not an allowed value")
