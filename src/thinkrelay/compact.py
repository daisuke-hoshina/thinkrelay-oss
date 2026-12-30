"""Compact のイベントを照合し、登録済みのローカル案件の正本を読み取る。"""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from .continuity_schema import validate_binding, validate_current
from .validation import Hold, check_mounts, checked_path, identifier
from .worktrees import _Unavailable, _file, _git, _management, _records, _sha


# 転送先や本文を含むフィールドは検査・保存・再利用しない。
_EVENTS = {
    "PreCompact": ("pre", {"trigger", "custom_instructions"}),
    "PostCompact": ("post", {"trigger", "compact_summary", "custom_instructions"}),
    "SessionStart": ("resume", {"source"}),
    "PreToolUse": ("resume", {"tool_name", "tool_input", "tool_use_id"}),
    "UserPromptSubmit": ("resume", {"prompt"}),
    "UnattendedResume": ("unattended", set()),
}
_COMMON = {"cwd", "hook_event_name", "boundary_id", "transcript_path", "permission_mode", "model"}
_CHILD = {"agent_id", "agent_type", "subagent_id", "parent_session_id", "parent_thread_id", "is_subagent"}


def _root(root):
    try:
        if not isinstance(root, Path) or not root.is_absolute() or root != Path.cwd():
            raise Hold("cwd_mismatch", "root")
        checked_path(str(root), "root", {})
        check_mounts([root])
    except OSError:
        raise Hold("unverified_path", "root") from None


def normalize(*, root: Path, binding: dict, boundary_id: str, stage: str, event: dict,
              auto_resume=False) -> None:
    """信頼済みの製品別経路、本人、作業場所、境界、段階が一致する入力だけを受ける。

    製品名は経路側で明示する。元イベントに境界がないときも、経路が独立に
    特定した boundary_id が必要。イベントのパスから原本や保存先を決めない。
    """
    validate_binding(binding, boundary_id)
    if type(event) is not dict:
        raise Hold("invalid_event", "event")
    if event.get("product") != binding["product"]:
        raise Hold("product_mismatch", "event")
    if event.get("session_id") != binding["session_id"]:
        raise Hold("session_mismatch", "event")
    if _CHILD.intersection(event):
        raise Hold("child_session", "event")
    if event.get("cwd") != str(root):
        raise Hold("cwd_mismatch", "event")
    if "boundary_id" in event and event["boundary_id"] != boundary_id:
        raise Hold("boundary_mismatch", "event")
    for key in ("project_id", "repo_id", "worktree_id"):
        if key in event and event[key] != binding[key]:
            raise Hold("binding_mismatch", "event")
    name = event.get("hook_event_name")
    if not isinstance(name, str) or name not in _EVENTS or _EVENTS[name][0] != stage:
        raise Hold("event_stage_mismatch", "event")
    token = "turn_id" if binding["product"] == "codex" else "prompt_id"
    if event.keys() - binding.keys() - _COMMON - _EVENTS[name][1] - {token}:
        raise Hold("unknown_event_field", "event")
    required = token == "turn_id" and stage in ("pre", "post")
    if (required or token in event) and not identifier(event.get(token)):
        raise Hold("invalid_event_id", "event")
    if stage in ("pre", "post") and event.get("trigger") not in ("manual", "auto"):
        raise Hold("invalid_trigger", "event")
    if (name == "SessionStart" and event.get("source") != "compact"
            and not (auto_resume and binding["product"] == "codex" and event.get("source") == "resume")):
        raise Hold("invalid_resume_source", "event")
    _root(root)


@contextmanager
def _open(name, parent=None, *, directory=False, watch_contents=True):
    """各要素でリンクを拒否する。検査中の置き換えと特殊ファイルも保留する。"""
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if directory:
        safe = stat.S_ISDIR(before.st_mode)
    else:
        safe = stat.S_ISREG(before.st_mode) and before.st_nlink == 1
    if not safe:
        raise Hold("unsafe_source", "continuity")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags | (os.O_DIRECTORY if directory else 0), dir_fd=parent)
    try:
        if not os.path.samestat(before, os.fstat(fd)):
            raise Hold("source_changed", "continuity")
        yield fd
        try:
            after = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            raise Hold("source_changed", "continuity") from None
        if (not os.path.samestat(before, after) or before.st_mode != after.st_mode
                or before.st_uid != after.st_uid
                or (watch_contents and (before.st_ctime_ns != after.st_ctime_ns or before.st_size != after.st_size))):
            raise Hold("source_changed", "continuity")
    finally:
        os.close(fd)


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError
    return values


@contextmanager
def _current(directory):
    ref = "continuity.current"
    try:
        # 同じ領域内で台帳の一時ファイルが増減しても、正本と親の実体が同じなら許容する。
        with _open(".thinkrelay", directory, directory=True, watch_contents=False) as private:
            area = os.fstat(private)
            if area.st_uid != os.geteuid() or area.st_mode & 0o077:
                raise Hold("unsafe_source", ref)
            with _open("current.json", private) as fd:
                info = os.fstat(fd)
                if info.st_uid != os.geteuid():
                    raise Hold("unsafe_source", ref)
                if info.st_size > 1024 * 1024:
                    raise Hold("oversized_source", ref)
                data = os.read(fd, info.st_size)
                if len(data) != info.st_size:
                    raise Hold("source_changed", ref)
                try:
                    result = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
                except (ValueError, RecursionError):
                    raise Hold("invalid_current", ref) from None
                if type(result) is not dict or {"head", "dirty"}.intersection(result):
                    raise Hold("invalid_current", ref)
                # Git の照合を終えてから _open が current.json の実体と変更時刻を再検査する。
                yield result
    except OSError:
        raise Hold("unreadable_source", ref) from None


def _entries(raw, *, index):
    """Git の NUL 区切りの記録をパス、モード、オブジェクト ID に分ける。"""
    result = {}
    for item in _records(raw):
        meta, name = item.split(b"\t", 1)
        if name.split(b"/", 1)[0] == b".thinkrelay":
            raise Hold("tracked_private", "git")
        if index:
            match = re.fullmatch(rb"H (100644|100755|160000) ([0-9a-f]{40}) 0", meta)
        else:
            match = re.fullmatch(rb"(100644|100755) blob ([0-9a-f]{40})", meta)
            if not match:
                match = re.fullmatch(rb"(160000) commit ([0-9a-f]{40})", meta)
        if not match or name in result:
            raise Hold("unsupported_entry", "git")
        result[name] = match.groups()
    return result


def _working(directory, prefix=b"", *, gitlinks=frozenset()):
    names = set(os.listdir(directory))
    reserved = {".git", ".thinkrelay"}
    if prefix and names & reserved:
        raise Hold("nested_project", "git")
    for name in names - reserved:
        path = prefix + os.fsencode(name)
        if path in gitlinks:
            # Only absent or empty checkouts are supported. Never descend into another project.
            with _open(name, directory, directory=True) as child:
                if os.listdir(child):
                    raise Hold("populated_submodule", "git")
            continue
        if stat.S_ISDIR(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
            with _open(name, directory, directory=True) as subdir:
                yield from _working(subdir, path + b"/", gitlinks=gitlinks)
            continue
        if any(link.startswith(path + b"/") for link in gitlinks):
            raise Hold("submodule_path_changed", "git")
        with _open(name, directory) as fd:
            info = os.fstat(fd)
            mode = b"100755" if info.st_mode & stat.S_IXUSR else b"100644"
            blob = hashlib.sha1(f"blob {info.st_size}\0".encode(), usedforsecurity=False)
            digest = hashlib.sha256()
            # 追記中のファイルを追い続けない。増加は _open の終了時にも検出する。
            remaining = info.st_size
            while remaining:
                chunk = os.read(fd, min(remaining, 65536))
                if not chunk:
                    raise Hold("source_changed", "git")
                remaining -= len(chunk)
                blob.update(chunk)
                digest.update(chunk)
            yield path, (mode, blob.hexdigest().encode()), digest.digest()


def _git_state(root, directory):
    # status/diff は外部フィルターを呼び得る。環境を分離した読み取り専用の
    # Git 操作と通常ファイルの全バイト照合を使い、mtime やサイズを信用しない。
    if _management(root):
        raise Hold("source_changed", "git")
    before = _file(root / ".git/index")
    head = _sha(_git(root, "rev-parse", "--verify", "HEAD^{commit}"))
    committed = _entries(_git(root, "ls-tree", "-rz", head), index=False)
    staged = _entries(_git(root, "ls-files", "--stage", "-vz"), index=True)
    links = {path for entries in (committed, staged) for path, (mode, _) in entries.items()
             if mode == b"160000"}
    for path in links:
        if committed.pop(path, None) != staged.pop(path, None):
            raise Hold("submodule_changed", "git")
    changes = {}
    for path, actual, content in _working(directory, gitlinks=links):
        base = committed.pop(path, None)
        entry = staged.pop(path, None)
        if base != entry or entry != actual:
            changes[path] = (entry, actual[0], content)
    try:
        after = _file(root / ".git/index")
    except FileNotFoundError:
        raise Hold("source_changed", "git") from None
    if (_management(root) or not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns
            or head != _sha(_git(root, "rev-parse", "--verify", "HEAD^{commit}"))):
        raise Hold("source_changed", "git")
    for path in committed.keys() | staged.keys():
        changes[path] = (staged.get(path), b"", b"")
    # ファイル名の改行・タブや複数ファイル間の境界が曖昧にならないようにする。
    digest = hashlib.sha256()
    for path, (entry, mode, content) in sorted(changes.items()):
        digest.update(path + b"\0" + b"".join(entry or ()) + b"\0" + mode + b"\0" + content)
    return head, digest.hexdigest()


def read_current(root: Path) -> dict:
    """単一の主作業ツリーから一回読み取る。安定性は呼び出し側の再読でも照合する。"""
    _root(root)
    try:
        with _open(root, directory=True) as directory, _current(directory) as current:
            try:
                current["head"], current["dirty"] = _git_state(root, directory)
            except (OSError, ValueError, RecursionError, _Unavailable):
                raise Hold("unreadable_source", "git") from None
            validate_current(current)
        return current
    except OSError:
        raise Hold("unreadable_source", "root") from None
