"""One trusted, explicit compact boundary per invocation. No event supplies a file path."""

import json
import os
from pathlib import Path
import stat
import sys

from .cli import _decode, _load
from .compact import normalize, read_current
from .continuity import audit, process, record_output
from .continuity_schema import validate_binding
from .validation import Hold, Refusal, fields, identifier, version


def _private(path, *, directory):
    info = path.lstat()
    valid = (stat.S_ISDIR(info.st_mode) if directory else
             stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if not valid or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise Hold("unsafe_location", "continuity")


def _trusted(root, config, *, dynamic=False):
    area = root / ".thinkrelay"
    path = root / config
    if path.parent != area or path.suffix != ".json" or path.name == "current.json":
        raise Hold("invalid_config_path", "config")
    _private(area, directory=True)
    _private(path, directory=False)
    store = area / "continuity"
    _private(store, directory=True)
    data = _load(path, "config")
    version(data, "config")
    fields(data, "config", "schema_version", "root", "binding", "boundary_id",
           "sequence", "ttl_seconds", "trigger", "turn_id")
    validate_binding(data["binding"], data["boundary_id"])
    if data["root"] != str(root):
        raise Hold("worktree_mismatch", "config")
    if data["trigger"] not in ("manual", "auto"):
        raise Hold("invalid_trigger", "config")
    if data["binding"]["product"] == "codex":
        if not identifier(data["turn_id"]) and not (dynamic and data["turn_id"] is None):
            raise Hold("invalid_turn", "config")
    elif data["turn_id"] is not None:
        raise Hold("invalid_turn", "config")
    for key in ("sequence", "ttl_seconds"):
        if type(data[key]) is not int or not 0 < data[key] < 2**63:
            raise Hold("invalid_limit", "config")
    return store, data


def reconcile(root, config, stage, event, *, clock=None, registered=False, automatic=None):
    dynamic = automatic is not None
    store, data = _trusted(root, config, dynamic=dynamic)
    context = dict(binding=data["binding"], boundary_id=data["boundary_id"])
    normalize(root=root, stage=stage, event=event, auto_resume=dynamic, **context)
    registration = None
    turn = data["turn_id"]
    if dynamic:
        turn, registration = automatic(data)
        if stage == "resume" and event["source"] == "resume" and "turn_id" not in event:
            # A thread can reopen before its first compression. Never use this
            # no-op for an interrupted save or a lost turn after a snapshot.
            if (turn is None or data["turn_id"] is not None) and (
                    not any(store.iterdir()) or not audit(store=store, sequence=data["sequence"], **context)):
                return dict(status="idle", reason="no_pending_compact", notify=False,
                            execution_candidates=[]), context
        if turn is None:
            raise Hold("turn_unconfirmed", "event")
    if registered and stage == "unattended":
        if (event.get("boundary_id") != data["boundary_id"]
                or event.get("turn_id") != turn):
            raise Hold("boundary_mismatch", "event")
    if stage in ("pre", "post"):
        if event["trigger"] != data["trigger"] or event.get("turn_id") != turn:
            raise Hold("boundary_mismatch", "event")
    elif stage == "resume" and event.get("hook_event_name") == "SessionStart":
        if "turn_id" in event and event["turn_id"] != turn:
            raise Hold("boundary_mismatch", "event")

    def read():
        if _trusted(root, config, dynamic=dynamic) != (store, data):
            raise Hold("config_changed", "config")
        if dynamic and automatic(data) != (turn, registration):
            raise Hold("boundary_changed", "config")
        return read_current(root)

    context.update(store=store, sequence=data["sequence"])
    if clock is not None:
        context["clock"] = clock
    outcome = process(**context, stage=stage, read=read, ttl_seconds=data["ttl_seconds"],
                      registration=registration,
                      resume_source=event["source"] if dynamic and stage == "resume" else None)
    return outcome, context


def _notice(result):
    if not result["notify"]:
        return {}
    current = result["current"]
    # Only bounded machine identifiers and counts. No user text or instructions from events.
    lines = [
        f"ThinkRelay {result['status']} ({result['reason']}). "
        "References only. Do not execute or resend on the basis of this notice.",
        f"Task {current['task_ref']}, decision {current['decision_ref']}, "
        f"remaining {current['remaining']}, revoked {current['revoked']}.",
        f"Completion {current['completion_ref'] or 'none'}.",
    ]
    for key in ("pending", "context_refs"):
        refs = current[key]
        lines.append(f"{key} ({len(refs)}): {', '.join(refs[:5]) or 'none'}")
        if len(refs) > 5:
            lines.append("More references in the current record.")
    return {"hookSpecificOutput": {"hookEventName": "SessionStart",
                                   "additionalContext": "\n".join(lines)}}


def main(*, config, stage, product, hook_output, registered=False):
    try:
        data = sys.stdin.buffer.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise Hold("oversized_event", "event")
        event = _decode(data, "event")
        if not isinstance(event, dict):
            raise Hold("invalid_event", "event")
        if product is not None and event.setdefault("product", product) != product:
            raise Hold("product_mismatch", "event")
        if hook_output and (stage == "unattended" or
                            (stage == "resume" and event.get("hook_event_name") != "SessionStart")):
            raise Hold("unsupported_output", "stage")
        if registered:
            from .project_hooks import handle
            result, context = handle(Path.cwd(), product=product, stage=stage, event=event)
        else:
            result, context = reconcile(Path.cwd(), config, stage, event)
    except (Refusal, OSError, ValueError, OverflowError) as error:
        reason = error.args[0] if isinstance(error, Refusal) else "unavailable"
        result = dict(status="skipped", reason=reason, notify=False, execution_candidates=[])
    try:
        print(json.dumps(_notice(result) if hook_output else dict(result, stage=stage)), flush=True)
        if result["notify"]:
            record_output(**context)
    except (Refusal, OSError, ValueError, OverflowError):
        # Output may already have been sent. Do not generate a second reply.
        print("ThinkRelay: output unconfirmed", file=sys.stderr)
        return 1
    if result["status"] in ("skipped", "retry"):
        if hook_output:
            print(json.dumps(dict(stage=stage, status=result["status"], reason=result["reason"])),
                  file=sys.stderr)
            return 1
        return 2
    return 0
