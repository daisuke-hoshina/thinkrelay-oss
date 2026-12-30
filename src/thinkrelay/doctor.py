"""信頼済みの正規化済み一覧から、起動前に確認すべき案件間の重複を調べる。"""

import re

from .validation import Hold, version


_PATHS = ("root", "store", "inbox", "watch")
_RESERVED = ("global", "current", "unknown")


def _record(value, ref, *names):
    if (type(value) is not dict or len(value) != len(names)
            or any(type(k) is not str or k not in names for k in value)):
        raise Hold("invalid_record", ref)


def _identifier(value):
    return type(value) is str and re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", value) is not None


def _path(value):
    if type(value) is not str or len(value) > 1024 or not value.startswith("/"):
        return False
    return all(part not in (".", "..") and re.fullmatch(r"[a-zA-Z0-9._-]+", part)
               for part in value[1:].split("/"))


def _validate(data):
    _record(data, "inventory", "schema_version", "target", "inventory_complete", "projects", "hooks")
    version(data, "inventory")
    if type(data["inventory_complete"]) is not bool:
        raise Hold("invalid_completeness", "inventory.inventory_complete")
    entries, hooks = data["projects"], data["hooks"]
    if type(entries) is not list or not 1 <= len(entries) <= 32:
        raise Hold("invalid_projects", "inventory.projects")
    if type(hooks) is not list or len(hooks) > 128:
        raise Hold("invalid_hooks", "inventory.hooks")

    projects = {}
    for project in entries:
        _record(project, "project", "id", *_PATHS, "notify")
        key = project["id"]
        if not _identifier(key) or key in _RESERVED or key in projects:
            raise Hold("invalid_project_id", "project.id")
        if not _identifier(project["notify"]):
            raise Hold("invalid_notify", "project.notify")
        if not all(_path(project[k]) for k in _PATHS):
            raise Hold("invalid_path", "project")
        projects[key] = project
    if not _identifier(data["target"]) or data["target"] not in projects:
        raise Hold("invalid_target", "inventory.target")

    # 対象外の設定も検証し、途中まで読んだ一覧で診断を確定しない。
    for hook in hooks:
        _record(hook, "hook", "scope", "guard", "destination")
        scope, guard, destination = hook["scope"], hook["guard"], hook["destination"]
        if not _identifier(scope) or (scope != "global" and scope not in projects):
            raise Hold("invalid_scope", "hook.scope")
        if type(guard) is not str or guard not in ("before", "after", "none", "unknown"):
            raise Hold("invalid_guard", "hook.guard")
        if not _identifier(destination) or (destination not in ("current", "unknown")
                                            and destination not in projects):
            raise Hold("invalid_destination", "hook.destination")
    return projects


def _overlap(a, b):
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def diagnose(data):
    """一覧の記載だけを比較する。clear は起動の許可を与えない。"""
    projects = _validate(data)
    target = data["target"]
    current = projects[target]
    reasons = set()
    if not data["inventory_complete"]:
        reasons.add("incomplete_inventory")
    for key, other in projects.items():
        if key == target:
            continue
        if any(_overlap(current[a], other[b]) for a in _PATHS for b in _PATHS):
            reasons.add("path_overlap")
        if current["notify"] == other["notify"]:
            reasons.add("notify_overlap")
    for hook in data["hooks"]:
        if hook["scope"] not in ("global", target):
            continue
        guard, destination = hook["guard"], hook["destination"]
        if guard in ("after", "none"):
            reasons.add("unsafe_guard")
        if destination not in ("current", "unknown", target):
            reasons.add("foreign_destination")
        if "unknown" in (guard, destination):
            reasons.add("unknown_hook")
    return dict(schema_version=1, status="hold" if reasons else "clear", reasons=sorted(reasons))
