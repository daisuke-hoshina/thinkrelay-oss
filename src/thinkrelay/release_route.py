"""管理版の手動接続コマンドをどの版へ渡せるかを判定する。"""

from typing import Final

__all__ = ["connection_route"]

_LAUNCHERS: Final = frozenset({"scoped", "legacy", "unknown"})
_BINDINGS: Final = frozenset(
    {"current", "retired", "unbound", "changed", "unknown"}
)


def connection_route(*, launcher: str, binding: str, recovery: bool) -> str:
    """振り分け結果のコードを返す。

    use_pinned は案件固定版へ振り分け可能という意味だけで、
    送信や実行の許可ではない。不正な入力は ValueError とする。
    """
    # 型を先に見るため、ハッシュ不可の値は集合の照合に届かない。
    if type(launcher) is not str or launcher not in _LAUNCHERS:
        raise ValueError("invalid launcher")
    if type(binding) is not str or binding not in _BINDINGS:
        raise ValueError("invalid binding")
    if type(recovery) is not bool:
        raise ValueError("invalid recovery")

    if launcher == "unknown":
        return "launcher_unverified"
    if launcher == "legacy":
        return "launcher_upgrade_required"

    if binding == "unknown":
        return "project_unverified"
    if binding == "changed":
        return "project_binding_changed"
    if binding == "unbound":
        return "setup_required"
    if binding == "retired" and not recovery:
        return "retired_project"
    return "use_pinned"
