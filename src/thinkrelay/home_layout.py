"""CLI とログインの配置だけを検査する。ファイル内容、認証、契約枠は確認しない。"""

from collections.abc import Iterable
from contextlib import ExitStack
from functools import partial
import os
from pathlib import Path
import stat

from .runtime_sources import CLI as _CLI


_TOOLS = {
    "claude-code": ("Claude Code 2.1.358", "Claude.ai"),
    "codex": ("Codex 0.180.0", "ChatGPT"),
}
_DIRECTORY = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW


def _action(adapter, component, *, existing=False):
    if component == "adapters":
        return "対象には Claude Code または Codex を指定してください。"
    if component == "home":
        if existing:
            return "通常ホームを変更せず、所有者・権限・リンクの有無を確認してください。"
        return "リンクを介さず、本人所有で権限が 0700 の専用 HOME を用意してください。"
    if component == "cli_home":
        return "CLI の配置元が本人所有で、リンクや他者の書き込み権限がないか確認してください。"
    tool, login = _TOOLS[adapter]
    if component.endswith("_parent"):
        parent = "親ディレクトリを本人所有にし、リンクと他者の書き込み権限を避けてください。"
    else:
        parent = ""
    if component.startswith("login") or component == "metadata":
        if existing:
            return (f"{tool} の標準配置を確認できません。認証の複製・リンクや権限変更をせず、"
                    "既存ログインの利用を保留してください。")
        return (parent + f"専用 HOME で公式の {tool} から本人が {login} にログインし、"
                "本人所有で権限が 0600 の通常ファイルを確認してください。")
    return (parent + f"指定した CLI 配置元で公式の {tool} の本人所有の実行ファイルと"
            "その版を直接指す入口リンクを確認してください。")


def _signature(info, ancestor):
    stable = (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid)
    # HOME より上の共有領域で、無関係な項目の更新を誤検出しない。
    return stable if ancestor else stable + (
        info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _observe(stack, report, parent, name, *, ancestor=False):
    """固定した親から直下の 1 要素を調べ、親を閉じる前に実体を再照合する。"""
    try:
        before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        report("missing")
        return None

    def confirm():
        try:
            after = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if _signature(after, ancestor) != _signature(before, ancestor):
                report("changed")
        except FileNotFoundError:
            report("changed")
        except OSError:
            report("unverified")

    stack.callback(confirm)
    return before


def _directory(stack, report, parent, name, *, ancestor=False, home=False):
    info = _observe(stack, report, parent, name, ancestor=ancestor)
    if info is None:
        return None
    mode = info.st_mode
    if stat.S_ISLNK(mode):
        return report("symlink")
    if not stat.S_ISDIR(mode):
        return report("wrong_type")
    if not ancestor:
        if info.st_uid != os.geteuid():
            return report("owner")
        if (home and stat.S_IMODE(mode) != 0o700) or mode & 0o022 or not mode & 0o100:
            return report("permissions")
    fd = os.open(name, _DIRECTORY, dir_fd=parent)

    def close():
        try:
            os.close(fd)
        except OSError:
            report("unverified")

    stack.callback(close)
    if _signature(os.fstat(fd), ancestor) != _signature(info, ancestor):
        return report("changed")
    return fd


def _inspect(stack, add, adapter, base, relative, component, targets=()):
    parent = base
    report = partial(add, adapter, component + "_parent")
    try:
        for name in relative.parts[:-1]:
            parent = _directory(stack, report, parent, name)
            if parent is None:
                return
        report = partial(add, adapter, component)
        info = _observe(stack, report, parent, relative.name)
        if info is None:
            return
        mode = info.st_mode
        if stat.S_ISLNK(mode) and not targets:
            reason = "symlink"
        elif not (stat.S_ISLNK(mode) if targets else stat.S_ISREG(mode)):
            reason = "wrong_type"
        elif info.st_uid != os.geteuid():
            reason = "owner"
        elif info.st_nlink != 1:
            reason = "hardlink"
        elif targets:
            # リンクをたどらず文字列だけを照合する。本体は独立して確認する。
            if os.readlink(relative.name, dir_fd=parent) in targets:
                return
            reason = "wrong_target"
        elif not info.st_size:
            reason = "empty"
        elif component == "metadata" and info.st_size > 4 * 1024 * 1024:
            reason = "oversized"
        elif component == "binary":
            if mode & 0o100 and not mode & 0o6022:
                return
            reason = "permissions"
        elif stat.S_IMODE(mode) != 0o600:
            reason = "permissions"
        else:
            return
        report(reason)
    except (OSError, ValueError, OverflowError):
        report("unverified")


def _scan(stack, add, cli_home, cli_base, login_base, adapter):
    name, login, _, version = _CLI[adapter]
    binary = Path(".local/share") / version
    launcher = Path(".local/bin") / name
    if cli_base is not None:
        targets = (str(cli_home / binary), os.path.relpath(cli_home / binary, cli_home / launcher.parent))
        _inspect(stack, add, adapter, cli_base, binary, "binary")
        _inspect(stack, add, adapter, cli_base, launcher, "launcher", targets)
    if login_base is not None:
        _inspect(stack, add, adapter, login_base, Path(login), "login")
        if adapter == "claude-code":
            _inspect(stack, add, adapter, login_base, Path(".claude.json"), "metadata")


def _base(stack, path, report, *, private):
    if (not isinstance(path, Path) or path.anchor != "/" or len(path.parts) < 2
            or ".." in path.parts or not str(path).isprintable() or len(os.fsencode(path)) > 4095):
        return report("unsafe_path")
    parent = None
    try:
        for index, part in enumerate(path.parts):
            last = index == len(path.parts) - 1
            parent = _directory(stack, report, parent, part, home=private and last, ancestor=not last)
            if parent is None:
                break
        return parent
    except (OSError, ValueError, OverflowError):
        return report("unverified")


def inspect_layout(home: Path | None, adapters: Iterable[str], *, cli_home=None, existing=False) -> dict:
    """指定した製品だけを固定順で確認し、入力値を含まない案内を返す。"""
    errors = {}

    def add(adapter, component, reason):
        errors.setdefault((adapter, component, reason), None)

    def problem(reason):
        add("common", "home", reason)

    selected = set()
    try:
        for value in adapters:
            if type(value) is not str or value not in _TOOLS:
                raise ValueError
            selected.add(value)
    except Exception:
        selected.clear()
    if not selected:
        add("common", "adapters", "invalid_adapters")
    else:
        with ExitStack() as stack:
            login = _base(stack, home, problem, private=not existing)
            if cli_home is None or cli_home == home:
                cli_home, cli = home, login
            else:
                cli = _base(stack, cli_home, partial(add, "common", "cli_home"), private=False)
            for adapter in _TOOLS:
                if adapter in selected:
                    _scan(stack, add, cli_home, cli, login, adapter)

    findings = [dict(adapter=a, component=c, reason=r, action=_action(a, c, existing=existing))
                for a, c, r in errors]
    return dict(status="hold" if findings else "layout_only", findings=findings,
                authentication="not_checked", billing="not_checked", launch_authorized=False)
