"""登録した担当、操作、対象を照合する。許可は今回の照合時点だけに限る。"""

from pathlib import Path

from .validation import (
    Deny, Hold, Refusal, check_mounts, checked_path, fields, generation, identifier, identifiers,
    overlap, revision_pair, version,
)


# 設定の grants で役割の上限を広げることはできない。
OPERATIONS = {
    "thinking_partner": {"read_report", "request"},
    "hub": {"assign", "update"},
    "spoke": {"edit", "submit"},
    "reviewer": {"inspect", "review"},
}


def _projects(registry, seen):
    version(registry, "registry")
    fields(registry, "registry", "schema_version", "projects")
    projects = registry["projects"]
    if not isinstance(projects, dict) or not projects:
        raise Hold("missing_projects", "registry.projects")

    locations = {}
    scopes = {}
    for name, project in projects.items():
        if not identifier(name):
            raise Hold("invalid_id", "registry.projects")
        ref = f"registry.projects.{name}"
        extra = ("parallel",) if isinstance(project, dict) and "parallel" in project else ()
        fields(project, ref, "root", "store", "inbox", "members", "task", "startup", *extra)
        root, store, inbox = (
            checked_path(project[key], f"{ref}.{key}", seen) for key in ("root", "store", "inbox")
        )
        if not store.is_relative_to(root) or not inbox.is_relative_to(root):
            raise Hold("outside_project", ref)
        if overlap(store, inbox):
            raise Hold("shared_location", f"{ref}.store", f"{ref}.inbox")
        for other, (previous, _, _) in locations.items():
            if overlap(root, previous):
                raise Hold("overlapping_roots", f"{ref}.root", f"registry.projects.{other}.root")
        locations[name] = root, store, inbox
        scopes[name] = _members(project, f"{ref}.members", root, seen)
        _task(project, f"{ref}.task")
        if extra:
            _parallel(project, scopes[name], store, inbox, f"{ref}.parallel")
        startup = project["startup"]
        fields(startup, f"{ref}.startup", "complete", "hooks")
        if type(startup["complete"]) is not bool or not isinstance(startup["hooks"], list):
            raise Hold("invalid_startup", f"{ref}.startup")
    check_mounts([root for root, _, _ in locations.values()])
    return locations, scopes


def _parallel(project, scopes, store, inbox, ref):
    config = project["parallel"]
    fields(config, ref, "owners", "policy", "capabilities")
    owners = config["owners"]
    if not isinstance(owners, dict) or not owners or not isinstance(config["capabilities"], dict):
        raise Hold("invalid_parallel", ref)
    sessions = set()
    areas = [store, inbox]
    for task_id, owner in owners.items():
        if not identifier(task_id) or not identifier(owner) or owner not in scopes:
            raise Hold("invalid_owner", ref)
        member = project["members"][owner]
        session = member["session"]
        if (member["role"] != "spoke" or session not in project["task"]["implementers"]
                or session in sessions):
            raise Hold("invalid_worker", f"{ref}.owners.{task_id}")
        area = scopes[owner].get("edit")
        if area is None or any(overlap(area, other) for other in areas):
            raise Hold("overlapping_scope", f"{ref}.owners.{task_id}")
        sessions.add(session)
        areas.append(area)


def _members(project, ref, root, seen):
    members = project["members"]
    if not isinstance(members, dict) or not members:
        raise Hold("missing_members", ref)
    scopes = {}
    for name, member in members.items():
        if not identifier(name):
            raise Hold("invalid_id", ref)
        path = f"{ref}.{name}"
        fields(member, path, "role", "product", "session", "generation", "grants")
        identifiers(member, path, "role", "session")
        if member["role"] not in OPERATIONS:
            raise Hold("unknown_role", f"{path}.role")
        product = member["product"]
        if not isinstance(product, str) or not product.strip() or not product.isprintable():
            raise Hold("invalid_product", f"{path}.product")
        generation(member["generation"], f"{path}.generation")
        grants = member["grants"]
        if not isinstance(grants, dict) or not all(map(identifier, grants)):
            raise Hold("invalid_grants", f"{path}.grants")
        scopes[name] = {
            op: checked_path(value, f"{path}.grants.{op}", seen, root=root)
            for op, value in grants.items()
        }
    if sum(member["role"] == "hub" for member in members.values()) > 1:
        raise Hold("ambiguous_hub", ref)
    return scopes


def _task(project, ref):
    task = project["task"]
    fields(task, ref, "owner", "generation", "implementers", "base_sha", "target_sha")
    identifiers(task, ref, "owner")
    generation(task["generation"], f"{ref}.generation")
    revision_pair(task, ref)
    owner = project["members"].get(task["owner"])
    if not owner or owner["role"] != "spoke" or owner["generation"] != task["generation"]:
        raise Hold("unverified_owner", f"{ref}.owner")
    sessions = task["implementers"]
    if (not isinstance(sessions, list) or not all(map(identifier, sessions))
            or owner["session"] not in sessions):
        raise Hold("unverified_implementers", f"{ref}.implementers")


def _startup(settings, ref):
    hooks = settings["hooks"]
    if not settings["complete"]:
        raise Hold("incomplete_startup", ref)
    # 未対応の起動設定が一つでもあれば、実行して確かめずに保留する。
    if hooks:
        hook = hooks[0]
        key = f"{ref}.hooks[0]"
        if isinstance(hook, dict) and hook.get("kind") == "write":
            raise Hold("startup_write", key)
        raise Hold("unknown_hook", key)


def _identity(registry, source, request, project, ref):
    members = project["members"]
    name = source["member_id"]
    member = members.get(name)
    path = f"{ref}.members.{name}"
    if not member:
        raise Deny("unregistered_member", "source.member_id", f"{ref}.members")
    if source["session"] != member["session"]:
        raise Deny("session_mismatch", "source.session", f"{path}.session")
    if source["generation"] != member["generation"]:
        raise Deny("stale_sender", "source.generation", f"{path}.generation")
    if request["role"] != member["role"]:
        raise Deny("role_mismatch", "request.role", f"{path}.role")
    if request["operation"] not in OPERATIONS[member["role"]]:
        raise Deny("forbidden_operation", "request.operation", f"{path}.role")

    # 兼任を別の担当名で登録しても、実装とレビューの分離は成立しない。
    for project_id, entry in registry["projects"].items():
        if project_id != source["project_id"] and source["session"] in entry["task"]["implementers"]:
            raise Deny("shared_session", "source.session",
                       f"registry.projects.{project_id}.task.implementers")
        for other, registered in entry["members"].items():
            if source["session"] != registered["session"]:
                continue
            if project_id != source["project_id"] or other != name:
                raise Deny("shared_session", "source.session",
                           f"registry.projects.{project_id}.members.{other}.session")


def _assignment(task, source, request, ref):
    if task["generation"] != request["owner_generation"]:
        raise Deny("stale_owner", "request.owner_generation", f"{ref}.generation")
    if request["role"] == "spoke" and source["member_id"] != task["owner"]:
        raise Deny("not_task_owner", "source.member_id", f"{ref}.owner")
    if request["role"] == "reviewer":
        if source["session"] in task["implementers"]:
            raise Deny("self_review", "source.session", f"{ref}.implementers")
        revision_pair(request, "request")
        for key in ("base_sha", "target_sha"):
            if request[key] != task[key]:
                raise Deny("revision_mismatch", f"request.{key}", f"{ref}.{key}")
    elif "base_sha" in request:
        raise Hold("unexpected_revision", "request.base_sha")


def _target(request, locations, grants, ref, seen):
    op = request["operation"]
    if op not in grants:
        raise Deny("not_granted", "request.operation", ref)
    root, store, inbox = locations
    target = checked_path(request["target"], "request.target", seen, root=root, target=True)
    if not target.is_relative_to(grants[op]):
        raise Deny("outside_grant", "request.target", f"{ref}.{op}")
    if op in {"edit", "inspect"}:
        if overlap(target, store) or overlap(target, inbox):
            raise Deny("protected_area", "request.target", "registry.projects")
    else:
        expected = store if op in {"assign", "update"} else inbox
        if not target.is_relative_to(expected):
            raise Deny("wrong_area", "request.target", "registry.projects")


def _message(source, request):
    version(source, "source")
    fields(source, "source", "schema_version", "project_id", "member_id", "session", "generation")
    identifiers(source, "source", "project_id", "member_id", "session")
    generation(source["generation"], "source.generation")
    version(request, "request")
    revisions = ("base_sha", "target_sha") if "base_sha" in request or "target_sha" in request else ()
    fields(request, "request", "schema_version", "project_id", "role", "operation",
           "target", "owner_generation", *revisions)
    identifiers(request, "request", "project_id", "role", "operation")
    generation(request["owner_generation"], "request.owner_generation")
    if source["project_id"] != request["project_id"]:
        raise Deny("project_mismatch", "source.project_id", "request.project_id")


def _evaluate(registry, source, request):
    _message(source, request)
    name = source["project_id"]
    seen = {}
    locations, scopes = _projects(registry, seen)
    if name not in locations:
        raise Deny("unregistered_project", "source.project_id", "registry.projects")
    root, _, _ = locations[name]
    ref = f"registry.projects.{name}"
    if Path.cwd() != root:
        raise Hold("cwd_mismatch", "cwd", f"{ref}.root")
    project = registry["projects"][name]
    _identity(registry, source, request, project, ref)
    _assignment(project["task"], source, request, f"{ref}.task")
    _startup(project["startup"], f"{ref}.startup")
    member_id = source["member_id"]
    grant_ref = f"{ref}.members.{member_id}.grants"
    _target(request, locations[name], scopes[name][member_id], grant_ref, seen)
    return ("allow", "authorized", "source", f"{grant_ref}.{request['operation']}",
            f"{ref}.task", f"{ref}.root", f"{ref}.startup", "request.target")


def result(source, request, decision, reason, *evidence):
    def label(obj, key):
        if isinstance(obj, dict) and identifier(obj.get(key)):
            return obj[key]
        return None

    return {
        "project_id": label(source, "project_id"),
        "member_id": label(source, "member_id"),
        "operation": label(request, "operation"),
        "decision": decision,
        "reason": reason,
        "evidence": list(evidence),
    }


def check(registry, source, request) -> dict:
    """registry と source は信頼済みの呼び出し元が依頼本文とは別に渡す。"""
    try:
        outcome = _evaluate(registry, source, request)
    except Refusal as exc:
        outcome = (exc.decision, *exc.args)
    except OSError:
        outcome = ("hold", "unverified_path", "cwd", "registry.projects")
    return result(source, request, *outcome)
