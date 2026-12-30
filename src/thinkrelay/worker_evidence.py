"""停止後に 2 担当の終了証拠を照合する純粋関数 (thinkrelay.worker_evidence)。"""

_ROLES = frozenset({"implementation", "test"})
_SETTLED = frozenset({"not_started", "ended"})
_STATES = _SETTLED | {"running", "stop_requested", "unknown", "absent"}


def worker_outcome(*, evidence: tuple[tuple[str, str], ...]) -> str:
    """none / ended / hold のいずれかを返す。契約外の入力は ValueError。"""
    if type(evidence) is not tuple:
        raise ValueError("evidence must be a tuple")

    # 判定より先に全要素を検証する。
    for item in evidence:
        if type(item) is not tuple or len(item) != 2:
            raise ValueError("evidence item must be a 2-item tuple")
        role, state = item
        if type(role) is not str or role not in _ROLES:
            raise ValueError("evidence role is invalid")
        if type(state) is not str or state not in _STATES:
            raise ValueError("evidence state is invalid")

    # 両役割がちょうど 1 件ずつでなければ保留。
    if len(evidence) != 2 or evidence[0][0] == evidence[1][0]:
        return "hold"

    states = {state for _, state in evidence}
    if not states <= _SETTLED:
        return "hold"
    return "ended" if "ended" in states else "none"
