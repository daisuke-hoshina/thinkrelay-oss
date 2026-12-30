"""Manual Hub observations, scoped to one accepted, two-role assignment.

The Hub checks native task records. We bind the reported identities and reserve
at most one stop per task in the same transaction as the mailbox update.
No vendor process is inspected or stopped here.
"""

import re

from .adapter import digest, encode
from .direct_sync import STOPPING
from .validation import Hold, identifier
from .worker_stop import stop_action

ROLES = ("implementation", "test")


def _require(ok, reason="invalid_worker"):
    if not ok:
        raise Hold(reason, "worker")


def validate(role, slot, observation, task_id):
    _require(role == ("thinking_partner" if observation == "confirm_ended" else "hub"), "wrong_role")
    _require(slot in ROLES and observation in
             ("started", "not_started", "running", "ended", "unknown", "absent",
              "late_ended", "confirm_ended"))
    _require(task_id is None if observation == "not_started" else identifier(task_id))


def enabled(joined):
    return all(joined.get(role, {}).get("worker_version") == 1 for role in ("hub", "thinking_partner"))


def apply(job, event, events):
    """Replay only durable transitions. Observations cannot change an identity."""
    _require(job and "worker_states" in job and not job.get("workers"), "worker_report_unavailable")
    _require(event["slot"] in ROLES)
    slot = event["slot"]
    rid = event["request_id"]
    new = event["observation"]
    states = job["worker_states"]
    current = states.get(slot)
    key = rid, "worker", slot
    ref = event["reference"]
    if new == "confirm_ended":
        _require(event["sender"] == "thinking_partner", "wrong_role")
        _require(job["state"] == "stop_received", "stop_receipt_required")
        _require(current == "late_ended" and events[key]["reference"] == ref, "worker_mismatch")
        states[slot] = "ended"
        return
    _require(event["sender"] == "hub", "wrong_role")
    if new in ("started", "not_started", "late_ended"):
        _require(current is None, "worker_already_bound")
        if new != "not_started":
            if new == "started":
                _require(job["state"] == "received", "request_not_received")
            else:
                _require(job["state"] in STOPPING, "stop_required")
            _require(isinstance(ref, str) and re.fullmatch("[a-f0-9]{64}", ref))
            # The native task must not belong to another slot or an earlier
            # request in this pair. Never put native IDs in public status.
            _require(("worker_identity", ref) not in events, "duplicate_worker")
            events["worker_identity", ref] = event
        else:
            _require(job["state"] in STOPPING and ref is None, "stop_required")
        events[key] = event
    else:
        _require(new in ("ended", "stop_requested") and current in ("started", "stop_requested"))
        _require(events[key]["reference"] == ref, "worker_mismatch")
        if new == "stop_requested":
            _require(job["state"] in STOPPING and current == "started", "stop_required")
        else:
            _require(job["state"] == "received" or job["state"] in STOPPING, "already_closed")
    states[slot] = new


def observe(log, job, events, req):
    _require(job and "worker_states" in job and not job.get("workers"), "worker_report_unavailable")
    _require(job["state"] == "received" or job["state"] in STOPPING, "already_closed")
    rid, slot, observation = req["request_id"], req["slot"], req["observation"]
    ref = digest(encode([req["pair_id"], req["task_id"]])) if req["task_id"] else None
    current = job["worker_states"].get(slot)
    if current is not None:
        _require(events[rid, "worker", slot]["reference"] == ref, "worker_mismatch")
    if observation not in ("started", "ended"):
        _require(job["state"] in STOPPING, "stop_required")
    record = None
    # A stop can overtake the ID binding of a task that was already launched.
    # Only report its completed exit. Never turn it into a stoppable worker.
    if observation == "confirm_ended":
        _require(current in ("late_ended", "ended") and
                 events[rid, "worker", slot]["observation"] == "late_ended", "worker_mismatch")
        action = "confirmed_ended"
        if current == "late_ended":
            record = "confirm_ended"
    elif observation == "late_ended":
        _require(current in (None, "late_ended"), "worker_already_bound")
        action = "await_tp"
        if current is None:
            record = "late_ended"
    elif current == "late_ended":
        raise Hold("tp_confirmation_required", "worker")
    elif observation == "started":
        _require(job["state"] == "received", "request_not_received")
        action = "registered"
        if current is None:
            record = "started"
    else:
        if observation in ("running", "ended"):
            _require(current is not None, "unknown_worker")
        effective = "ended" if current == "ended" else observation
        action = stop_action(state=effective, stop_sent=current == "stop_requested")
        if action == "stop_once":
            record = "stop_requested"
        elif effective in ("not_started", "ended") and current != effective:
            record = effective
    if record is not None:
        event = dict(kind="worker", sender=req["role"], pair=req["pair_id"], request_id=rid,
                     slot=slot, observation=record, reference=ref)
        apply(job, event, events)
        log.append(event)
    return dict(status=job["state"], slot=slot, action=action)
