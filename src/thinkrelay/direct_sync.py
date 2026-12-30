"""Typed local records for a direct instruction to a manually opened Hub.

Only a deliberate TP read returns a summary. Notices are repeatable observations,
not jobs. Receipt, agreement on scope, and confirmed worker exit are distinct.
"""

from .adapter import digest, encode
from .direct_policy import direct_action
from .validation import Hold, identifier
from .worker_evidence import worker_outcome

# The envelope also requires the authenticated actor and the current pair.
FIELDS = {
    "direct": ("notice_id", "instruction", "scope", "summary"),
    "read-update": ("notice_id",),
    "ack-update": ("notice_id", "receipt", "resolution"),
    "stopped": ("workers",),
    "confirm-stop": ("workers",),
}
EVENTS = (FIELDS.keys() - {"read-update"}) | {"update-conflict"}
CLOSED = ("collected", "stop_confirmed")
STOPPING = ("stop_requested", "taking_stop", "stop_received")


def _require(ok, reason):
    if not ok:
        raise Hold(reason, "direct")


def supported(joined):
    return all(joined.get(role, {}).get("direct_version") == 1 for role in ("hub", "thinking_partner"))


def validate(action, req):
    sender = "hub" if action in ("direct", "stopped", "update-conflict") else "thinking_partner"
    _require(req["role"] == sender, "wrong_role")
    if action == "update-conflict" or "notice_id" in FIELDS[action]:
        _require(identifier(req["notice_id"]), "invalid_notice")
    if action == "direct":
        text = req["summary"]
        _require(type(text) is str and text.strip() and len(text) <= 512 and text.isprintable(),
                 "invalid_summary")
        _require(req["instruction"] in ("change", "resume") and
                 req["scope"] in ("same", "expanded", "unknown") and
                 (req["instruction"] == "change" or req["scope"] == "unknown"), "invalid_instruction")
    if action == "ack-update":
        _require(req["resolution"] in ("recorded", "scope_matches"), "invalid_resolution")
    if action in ("stopped", "confirm-stop"):
        _require(req["workers"] in ("none", "ended"), "workers_unverified")


def _state(job):
    if job["state"] in CLOSED:
        return "closed"
    return "stopping" if job["state"] in STOPPING else "open"


def pending(job):
    return any(not item["acknowledged"] for item in job.get("updates", {}).values())


def blocked(job):
    return bool(job.get("update_conflict")) or any(
        item["resolution"] != "scope_matches" for item in job.get("updates", {}).values())


def needs_attention(job):
    return (pending(job) or (job.get("update_conflict") and _state(job) == "open")
            or (job["state"] == "stop_received" and
                ("workers" in job or "late_ended" in job.get("worker_states", {}).values())))


def disposition(job, kind, scope):
    # A change before receipt or after submission cannot amend the approved input.
    conflict = blocked(job) or job["state"] in ("pending", "taking_request", "answered", "taking_reply")
    return direct_action(kind=kind, state=_state(job), scope=scope, conflict=conflict)


def _key(event):
    return event["request_id"], event["kind"], event.get("notice_id")


def _original(event, events):
    key = event["request_id"], "direct", event["notice_id"]
    _require(key in events, "unknown_notice")
    return events[key]


def apply(job, event, events):
    """Reduce the same events on append and on recovery. Keep text out of status."""
    action = event["kind"]
    _require(job is not None and _key(event) not in events, "invalid_update_history")
    _require(job["state"] not in CLOSED, "already_closed")
    if action == "direct":
        updates = job.setdefault("updates", {})
        _require(len(updates) < 32, "update_limit")
        result = disposition(job, event["instruction"], event["scope"])
        updates[event["notice_id"]] = dict(instruction=event["instruction"], scope=event["scope"],
                                            disposition=result, acknowledged=False, resolution=None)
    elif action == "update-conflict":
        _original(event, events)
        job["update_conflict"] = True
    elif action == "ack-update":
        original = _original(event, events)
        _require(event["receipt"] == digest(encode(original)), "invalid_receipt")
        item = job["updates"][event["notice_id"]]
        if event["resolution"] == "scope_matches":
            _require(job["state"] == "received" and not job.get("update_conflict")
                     and item["disposition"] == "notify_change",
                     "review_required")
        item.update(acknowledged=True, resolution=event["resolution"])
    elif action == "stopped":
        _require(job["state"] in STOPPING, "stop_required")
        if job.get("stage_worker_reported"):
            _require(event["workers"] == "ended", "workers_unverified")
        if "worker_states" in job:
            # Neither a launch nor a late report awaiting the TP proves exit.
            evidence = tuple((slot, "unknown" if state in ("started", "late_ended") else state)
                             for slot, state in job["worker_states"].items())
            _require(worker_outcome(evidence=evidence) == event["workers"], "workers_unverified")
        job["workers"] = event["workers"]
    elif action == "confirm-stop":
        _require(job["state"] == "stop_received", "stop_receipt_required")
        _require(not pending(job), "update_pending")
        _require(job.get("workers") == event["workers"], "workers_unverified")
        job["state"] = "stop_confirmed"
    events[_key(event)] = event


def operate(log, job, joined, events, action, req):
    _require(supported(joined), "direct_protocol_required")
    _require(job is not None, "unknown_request")
    event = dict(pair=req["pair_id"], sender=req["role"], kind=action, request_id=req["request_id"],
                 **{k: req[k] for k in FIELDS[action]})
    result = dict(delegate_once=False, resume_authorized=False)
    if action == "read-update":
        original = _original(event, events)
        return dict(result, status="update", summary=original["summary"], receipt=digest(encode(original)),
                    **job["updates"][req["notice_id"]])
    stored = events.get(_key(event))
    if stored is not None:
        if (action == "direct" and stored != event and job["state"] not in CLOSED
                and not job.get("update_conflict")):
            # Preserve the original. Persist only the fact of conflicting input,
            # even if the earlier notice has already been acknowledged.
            conflict = dict(pair=event["pair"], sender=event["sender"], kind="update-conflict",
                            request_id=event["request_id"], notice_id=event["notice_id"])
            apply(job, conflict, events)
            log.append(conflict)
            return dict(result, status="hold", reason="message_conflict")
        _require(stored == event, "message_conflict")
    else:
        apply(job, event, events)
        log.append(event)
    if action in ("direct", "ack-update"):
        result.update(job["updates"][req["notice_id"]])
    return dict(result, status=job["state"], duplicate=stored is not None)


def label(job):
    if job["state"] in STOPPING:
        if "late_ended" in job.get("worker_states", {}).values():
            return "担当の終了を事後報告・TP の照合待ち"
        if job.get("workers") and job["state"] == "stop_received":
            return "停止報告あり・TP の照合待ち"
        return None
    if job["state"] not in CLOSED:
        if job.get("update_conflict"):
            return "直接指示の内容が競合・照合待ち"
        if pending(job):
            return "直接指示あり・TP の受領待ち"
        if blocked(job):
            return "変更または再開の判断待ち"
    return None
