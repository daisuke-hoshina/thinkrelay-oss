"""M02-B の便の形式と経路。便の自己申告と受信経路の情報を分離する。"""

import json
import re
from datetime import datetime

from .core import check
from .validation import Deny, Hold, fields, generation, identifier, identifiers, revision_pair, version


COMMON = ("schema_version", "project_id", "message_id", "kind", "request_id",
          "sender", "recipient", "reply_to", "sent_at", "payload")
ASSIGNMENT = ("task_id", "dispatch_id", "attempt", "owner_generation")
SCOPE = ("spec_ref", "policy_ref", "scope_ref", "deadline")
PAYLOAD = {
    "request": (*SCOPE, "goal_ref", "exclusions_ref", "criteria_ref", "task_ids", "review_required"),
    "dispatch": (*SCOPE, "depends_on"),
    "ack": (),
    "progress": ("evidence_ref",),
    "result": ("run_id", "evidence_ref", "artifact_ref", "target_sha"),
    "review": ("base_sha", "target_sha", "verdict", "evidence_ref"),
}


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def equivalent(a, b):
    return a.keys() == b.keys() and all(
        a[k] == b[k] for k in a if k not in ("message_id", "sent_at")
    )


def timestamp(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    raise Hold("invalid_timestamp", "message")


def validate(message):
    version(message, "message")
    kind = message.get("kind")
    if not identifier(kind) or kind not in PAYLOAD:
        raise Hold("unsupported_kind", "message.kind")
    extra = () if kind == "request" else ASSIGNMENT
    fields(message, "message", *COMMON, *extra)
    identifiers(message, "message", "project_id", "message_id", "request_id", "sender", "recipient")
    timestamp(message["sent_at"])
    if kind == "request":
        if message["reply_to"] is not None:
            raise Deny("wrong_reply", "message.reply_to")
    else:
        identifiers(message, "message", "reply_to", "task_id", "dispatch_id")
        for key in ("attempt", "owner_generation"):
            generation(message[key], f"message.{key}")
    payload = message["payload"]
    fields(payload, "payload", *PAYLOAD[kind])
    for key, value in payload.items():
        if key == "scope_ref":
            if not isinstance(value, str) or not value.strip() or not value.isprintable():
                raise Hold("invalid_scope", "payload.scope_ref")
        elif key == "deadline":
            timestamp(value)
        elif key in ("task_ids", "depends_on"):
            if (not isinstance(value, list) or not all(map(identifier, value))
                    or len(value) != len(set(value)) or (key == "task_ids" and not value)):
                raise Hold("invalid_tasks", f"payload.{key}")
        elif key == "review_required":
            if type(value) is not bool:
                raise Hold("invalid_review_policy", "payload.review_required")
        elif key == "verdict":
            if value not in ("pass", "reject"):
                raise Hold("invalid_verdict", "payload.verdict")
        elif key == "artifact_ref" and value is None:
            continue
        elif not identifier(value):
            raise Hold("invalid_id", f"payload.{key}")
    if kind == "review":
        revision_pair(payload, "payload")


def authorize(registry, source, project_id, role, op, path, generation, **extra):
    request = dict(schema_version=1, project_id=project_id, role=role,
                   operation=op, target=path, owner_generation=generation, **extra)
    result = check(registry, source, request)
    if result["decision"] != "allow":
        error = Hold if result["decision"] == "hold" else Deny
        raise error(result["reason"], *result["evidence"])


def task_for(project, task_id):
    if "parallel" not in project:
        return project["task"]
    owner = project["parallel"]["owners"].get(task_id)
    if owner is None:
        raise Deny("unregistered_task", "message.task_id")
    return dict(project["task"], owner=owner, generation=project["members"][owner]["generation"])


def route(registry, hub, message, source):
    project_id = hub["project_id"]
    project = registry["projects"][project_id]
    task = project["task"]
    kind = message["kind"]
    if message["project_id"] != project_id:
        raise Deny("project_mismatch", "message.project_id")
    if not isinstance(source, dict) or source.get("member_id") != message["sender"]:
        raise Deny("sender_mismatch", "message.sender")
    if "parallel" in project and kind != "request":
        # 登録の現担当を選んだ上で、通常の役割・権限・世代判定を通す。
        task = task_for(project, message["task_id"])
        projects = {**registry["projects"], project_id: dict(project, task=task)}
        registry = dict(registry, projects=projects)
    recipient = task["owner"] if kind == "dispatch" else hub["member_id"]
    if message["recipient"] != recipient:
        raise Deny("wrong_recipient", "message.recipient")
    if kind == "dispatch":
        authorize(registry, source, project_id, "hub", "assign", project["store"],
                  message["owner_generation"])
        authorize_scope(registry, project_id, message)
        return
    extra = {}
    if kind == "review":
        role, operation = "reviewer", "review"
        extra = {key: message["payload"][key] for key in ("base_sha", "target_sha")}
    elif kind == "request":
        role, operation = "thinking_partner", "request"
    else:
        role, operation = "spoke", "submit"
    # review は現 Reviewer 自身の権限を検査する。対象世代は起動済みの割当と照合する。
    owner = task["generation"] if kind in ("request", "review") else message["owner_generation"]
    authorize(registry, source, project_id, role, operation, project["inbox"], owner, **extra)


def authorize_scope(registry, project_id, message):
    project = registry["projects"][project_id]
    owner = message["recipient"]
    member = project["members"][owner]
    if "parallel" in project and message["payload"]["scope_ref"] != member["grants"]["edit"]:
        raise Deny("wrong_work_area", "payload.scope_ref")
    source = dict(schema_version=1, project_id=project_id, member_id=owner,
                  session=member["session"], generation=member["generation"])
    authorize(registry, source, project_id, "spoke", "edit",
              message["payload"]["scope_ref"], message["owner_generation"])
