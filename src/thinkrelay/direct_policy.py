"""本人から Hub への直接指示を判定する純粋関数。

戻り値は次の対応の名前だけで、許可・再開・送信・入出力は行わない。
"""

_KINDS = ("progress", "change", "stop", "resume")
_STATES = ("open", "stopping", "closed")
_SCOPES = ("same", "expanded", "unknown")


def _require_choice(name: str, value: object, allowed: tuple[str, ...]) -> None:
    # 型を先に確かめ、str 以外の値とは比較もハッシュ計算もしない。
    if type(value) is not str or value not in allowed:
        raise ValueError(f"invalid {name}")


def direct_action(*, kind: str, state: str, scope: str, conflict: bool) -> str:
    """分類済みの指示に対する対応名を返す。不正な入力は ValueError。"""
    _require_choice("kind", kind, _KINDS)
    _require_choice("state", state, _STATES)
    _require_choice("scope", scope, _SCOPES)
    if type(conflict) is not bool:
        raise ValueError("invalid conflict")

    if kind == "progress":
        return "local_answer"
    if state == "closed":
        return "already_closed"
    if kind == "stop":
        # 競合より停止を優先する。stop_recorded は停止完了の証拠ではない。
        return "request_stop" if state == "open" else "stop_recorded"
    if conflict:
        return "reconcile_first"
    if kind == "resume":
        return "review_required"
    if state == "stopping":
        return "reconcile_first"
    # notify_change は TP への通知であり、許可を意味しない。
    return "notify_change" if scope == "same" else "review_required"
