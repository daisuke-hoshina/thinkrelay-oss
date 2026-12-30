"""指定された標準設定だけを読み、起動前に確認が必要な理由を返す。"""

from contextlib import ExitStack
from functools import partial
import json
import math
import os
from pathlib import Path
import stat
import tomllib


_SETTINGS = {
    ".claude": ("claude-code", ("settings.json", "settings.local.json")),
    ".codex": ("codex", ("hooks.json", "config.toml")),
}
_LIMIT = 64 * 1024
_UNVERIFIED = "hook_config_unverified"
_DIRECTORY = os.O_PATH | os.O_NOFOLLOW | os.O_DIRECTORY
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_NOATIME


class _Issue(ValueError):
    """Only local, fixed categories can reach the report."""

    def __init__(self, kind):
        self.kind = kind


def _kind(error):
    if isinstance(error, _Issue):
        return error.kind
    if isinstance(error, OSError):
        return "unreadable"
    return "parse_error"


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _check_owner(info, *, directory):
    access = 0o500 if directory else 0o400
    if (info.st_uid != os.geteuid() or info.st_mode & 0o022
            or info.st_mode & access != access):
        raise _Issue("directory_permissions" if directory else "file_permissions")


def _close(fd, report):
    try:
        os.close(fd)
    except (OSError, ValueError):
        report("unreadable")


def _recheck(parent, name, before, report, *, ancestor=False):
    # Check absence as well as identity. Keep the original scope even on late changes.
    try:
        after = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        if before is not None:
            report("changed")
    except (OSError, ValueError):
        report("unreadable")
    else:
        # /tmp 等の祖先にある他のファイルは照合対象に含めない。
        if (before is None or not os.path.samestat(before, after)
                or not ancestor and _signature(before) != _signature(after)):
            report("changed")


def _base(path, stack, report):
    if not isinstance(path, Path) or path.anchor != "/" or ".." in path.parts or len(path.parts) < 2:
        raise _Issue("unsafe_path")
    parent = None
    for index, part in enumerate(path.parts):
        fd = os.open(part, _DIRECTORY, dir_fd=parent)
        stack.callback(_close, fd, report)
        info = os.fstat(fd)
        stack.callback(_recheck, parent, part, info, report, ancestor=index < len(path.parts) - 1)
        parent = fd
    _check_owner(info, directory=True)
    return parent


def _open(parent, name, stack, report, *, directory=False):
    try:
        before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        stack.callback(_recheck, parent, name, None, report)
        return None
    if directory:
        if not stat.S_ISDIR(before.st_mode):
            raise _Issue("unsafe_path")
    elif not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise _Issue("unsafe_path")
    elif not 0 <= before.st_size <= _LIMIT:
        raise _Issue("oversized")
    _check_owner(before, directory=directory)
    fd = os.open(name, _DIRECTORY if directory else _READ, dir_fd=parent)
    stack.callback(_close, fd, report)
    if _signature(before) != _signature(os.fstat(fd)):
        raise _Issue("changed")
    stack.callback(_recheck, parent, name, before, report)
    return fd


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _declared(value, *, claude, depth=0):
    """無効・空の宣言も拾う。設定値やコメントを命令として解釈しない。"""
    if depth > 32:
        raise ValueError
    found = False
    if isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            if ("hook" in key.casefold() or key in {"notify", "command"}
                    or claude and key in {"statusLine", "fileSuggestion", "apiKeyHelper",
                                          "awsAuthRefresh", "awsCredentialExport", "otelHeadersHelper"}):
                found = True
            found |= _declared(item, claude=claude, depth=depth + 1)
    elif isinstance(value, list):
        for item in value:
            found |= _declared(item, claude=claude, depth=depth + 1)
    elif isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError
    return found


def _inspect(fd, name, observe_keys=None):
    before = os.fstat(fd)
    _check_owner(before, directory=False)
    if before.st_nlink != 1 or not 0 <= before.st_size <= _LIMIT:
        raise _Issue("changed")
    data = os.read(fd, before.st_size)
    if len(data) != before.st_size or _signature(before) != _signature(os.fstat(fd)):
        raise _Issue("changed")
    text = data.decode("utf-8")
    if name == "config.toml":
        # ドット区切りのキーは改行をまたげない。パーサーが深い階層を構築する前に
        # 一行の区切り数に上限を設ける。値やコメントにのみ多い場合も保留する。
        if any(line.count(".") > 128 for line in text.split("\n")):
            raise ValueError
        obj = tomllib.loads(text)
    else:
        obj = json.loads(text, object_pairs_hook=_unique)
    if not isinstance(obj, dict) or (name == "hooks.json" and obj and "hooks" not in obj):
        raise ValueError
    declared = _declared(obj, claude=name.startswith("settings"))
    if observe_keys is not None:
        observe_keys(frozenset(obj))
    return declared


def _scan(directory, names, stack, report, observe_keys):
    for name in names:
        try:
            fd = _open(directory, name, stack, report)
            if fd is not None and _inspect(fd, name, observe_keys):
                report("declaration")
        except (OSError, ValueError, RecursionError, OverflowError) as error:
            report(_kind(error))


def hook_findings(root: Path, *, home: Path | None = None,
                  details: set[tuple[str, str, str]] | None = None, observe_keys=None) -> list[str]:
    """案件と明示されたホーム直下の 4 設定だけを点検する。起動許可には使えない。

    設定は本人所有のローカルな通常ファイルを想定。管理者設定、マウント別名、
    プラグインの実体、検査終了後の変更等は確認しない。
    """
    reasons = set()
    locations = [(root, "project")]
    if home is not None:
        locations.append((home, "home"))

    def record(scope, tool, kind):
        if kind == "declaration":
            reasons.add("project_hooks" if scope == "project" else "global_hooks")
        else:
            reasons.add(_UNVERIFIED)
        if details is not None:
            details.add((scope, tool, kind))

    # すべての入力を読み終えるまでディレクトリを固定して、最後に再照合する。
    with ExitStack() as stack:
        for base, scope in locations:
            report = partial(record, scope, "common")
            try:
                parent = _base(base, stack, report)
            except (OSError, ValueError) as error:
                report(_kind(error))
                continue
            for folder, (tool, names) in _SETTINGS.items():
                report = partial(record, scope, tool)
                try:
                    directory = _open(parent, folder, stack, report, directory=True)
                except (OSError, ValueError) as error:
                    report(_kind(error))
                    continue
                if directory is not None:
                    observer = partial(observe_keys, scope, tool) if observe_keys is not None else None
                    _scan(directory, names, stack, report, observer)
    return sorted(reasons)
