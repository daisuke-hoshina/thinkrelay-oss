"""Local text handoff for a pair of consenting Connect clients. Never invoke an agent."""

from contextlib import contextmanager
from functools import partial
import hmac
import re
import secrets
import time

from . import connect, direct_sync, worker_control
from .adapter import digest, encode
from .continuity_store import journal
from .handoff import handoff_label
from .project import CONFIG, PRIVATE
from .validation import Hold, fields, identifier


_TP = "thinking_partner"
_HUB = "hub"
REQUEST_LIMIT = 8192
REPLY_LIMIT = 65536
_OTHER = {_TP: _HUB, _HUB: _TP}
_IDENTITY = ("project_id", "role", "registration_id", "session_id", "key")
_ARGS = {
    "init": (), "plan": (), "join": ("pair_id",), "status": ("pair_id",),
    "request": ("pair_id", "request_id", "text"), "reply": ("pair_id", "request_id", "text"),
    "take": ("pair_id", "request_id"), "stop": ("pair_id", "request_id"),
    "ack": ("pair_id", "request_id", "receipt"),
    "wait": ("pair_id", "seconds"),
    "receive-stop": ("pair_id", "request_id"),
    "worker": ("pair_id", "request_id", "slot", "observation", "task_id"),
    **{name: ("pair_id", "request_id", *keys) for name, keys in direct_sync.FIELDS.items()},
}


def _require(condition, code):
    if not condition:
        raise Hold(code, "mailbox")


def text_report(text, *, reply, legacy=False, truncated=False):
    """Use one text policy at preview and delivery. Return no input fragments."""
    limit = REPLY_LIMIT if reply and not legacy else REQUEST_LIMIT
    reasons = []
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        size = None
        reasons.append("invalid_utf8")
    if not text.strip() and not truncated:
        reasons.append("blank")
    if len(text) > limit:
        reasons.append("character_limit")
    if size is not None and size > limit:
        reasons.append("byte_limit")
    allowed = "\n\r\t" if legacy else "\n\r\t\u3000"
    forbidden = any(not c.isprintable() and c not in allowed for c in text)
    if forbidden:
        reasons.append("forbidden_character")
    if truncated:
        reasons.append("input_truncated")
    return dict(characters=len(text), utf8_bytes=size, counts_exact=not truncated and size is not None,
                character_limit=limit, byte_limit=limit, reasons=reasons,
                forbidden_characters=forbidden if forbidden or not truncated else None)


def _validate(action, req):
    _require(action in _ARGS, "invalid_action")
    fields(req, "mailbox", *_IDENTITY, *_ARGS[action])
    actor = {key: req[key] for key in _IDENTITY}
    connect._validate("resume", actor)
    role = actor["role"]
    _require(role in _OTHER and (action not in ("init", "request", "receive-stop") or role == _TP)
             and (action != "reply" or role == _HUB), "wrong_role")
    if "request_id" in req:
        _require(identifier(req["request_id"]), "invalid_request")
    if action == "wait":
        _require(type(req["seconds"]) is int and 1 <= req["seconds"] <= 30, "invalid_wait")
    if action in direct_sync.FIELDS:
        direct_sync.validate(action, req)
    if action == "worker":
        worker_control.validate(role, req["slot"], req["observation"], req["task_id"])
    if action in ("ack", "ack-update"):
        _require(type(req["receipt"]) is str and re.fullmatch("[0-9a-f]{64}", req["receipt"]),
                 "invalid_receipt")
    if "text" in req:
        text = req["text"]
        _require(type(text) is str and not text_report(text, reply=action == "reply")["reasons"],
                 "invalid_text")
    return actor


def _pair(data, config, stopped, actor):
    connect._update(data, config, stopped, "resume", actor, manual=True)
    peers = {}
    for role in _OTHER:
        status = connect._update(data, config, stopped, "status",
                                 dict(role=role, project_id=actor["project_id"]), manual=True)
        _require(status["status"] == "registered", "peer_unavailable")
        peers[role] = status["registration_id"]
    return _pair_id(data, peers)


def _pair_id(data, peers):
    return digest(encode(["local-text-v1", data["binding"], peers]))


def _transition(job, action, sender):
    """The addressee claims text once. A lost read must not trigger another delivery."""
    if action == "request":
        _require(job is None and sender == _TP, "request_conflict")
        return dict(state="pending", recipient=_HUB)
    _require(job is not None, "unknown_request")
    state = job["state"]
    if (action in ("take", "ack", "reply") and state not in direct_sync.STOPPING
            and direct_sync.blocked(job)):
        raise Hold("direct_update_unresolved", "mailbox")
    if action == "take":
        _require(job["recipient"] == sender, "nothing_pending")
        return dict(state={"pending": "taking_request", "answered": "taking_reply",
                           "stop_requested": "taking_stop"}[state], recipient=None)
    if action == "ack":
        return dict(state={"taking_request": "received", "taking_reply": "collected",
                           "taking_stop": "stop_received"}[state], recipient=None)
    if action == "reply":
        _require(state == "received" and sender == _HUB, "reply_not_expected")
        _require(all(value == "ended" for value in job.get("worker_states", {}).values()),
                 "workers_unverified")
        return dict(state="answered", recipient=_TP)
    _require(action == "stop" and direct_sync.disposition(job, "stop", "unknown") == "request_stop",
             "already_closed")
    return dict(state="stop_requested", recipient=_OTHER[sender])


def _snapshot(log, pair):
    joined, jobs, events, ids = {}, {}, {}, set()
    for entry in log.events:
        sender, kind = entry["sender"], entry["kind"]
        if kind != "join":
            ids.add(entry["request_id"])
        if entry["pair"] != pair:
            continue
        if kind == "join":
            _require(sender not in joined, "duplicate_join")
            joined[sender] = entry
            continue
        rid = entry["request_id"]
        if kind == "stage":
            owner_event = entry["op"] in ("resume", "codex_reserved", "codex_reviewed", "codex_failed")
            _require((rid, "request") in events and "stage_plan" in events[rid, "request"]
                     and sender == (_TP if owner_event else _HUB), "invalid_stage_history")
            if entry["op"] in ("blocked", "codex_failed"):
                jobs[rid]["stage_hold"] = {k: entry["info"][k] for k in ("reason", "reasons", "slot", "phase")
                                           if k in entry["info"]}
            if entry["op"] in ("started", "submit", "review"):
                jobs[rid]["stage_worker_reported"] = True
            continue
        if kind == "worker":
            worker_control.apply(jobs.get(rid), entry, events)
            continue
        if kind in direct_sync.EVENTS:
            _require(direct_sync.supported(joined), "direct_protocol_required")
            direct_sync.validate(kind, dict(entry, role=sender))
            direct_sync.apply(jobs.get(rid), entry, events)
            continue
        transition = _transition(jobs.get(rid), kind, sender)
        if entry.get("track_workers") is True:
            _require(kind == "ack" and transition["state"] == "received" and sender == _HUB
                     and worker_control.enabled(joined) and "tp_decision" in events[rid, "request"],
                     "invalid_worker_history")
            transition["worker_states"] = {}
        jobs.setdefault(rid, {}).update(transition)
        events[rid, kind] = entry
    return joined, jobs, events, ids


def _operate(log, pair, role, action, req, before_append=None, *, request_guard=None):
    joined, jobs, events, ids = _snapshot(log, pair)
    if action == "join":
        event = dict(pair=pair, sender=role, kind="join")
        # An old join is immutable. Both clients must understand the new events.
        if role not in joined or "direct_version" in joined[role]:
            event["direct_version"] = 1
        if role not in joined or "worker_version" in joined[role]:
            event["worker_version"] = 1
        if before_append is not None:
            before_append(log.events, event, {})
        if role not in joined:
            log.append(event)
            joined[role] = event
        else:
            _require(joined[role] == event, "join_policy_changed")
        return dict(status="paired" if len(joined) == 2 else "waiting_for_peer")
    if action == "wait" and joined.keys() == {role}:
        # The first session may start listening before its peer has joined.
        # Keep waiting without exposing messages or implicitly joining the peer.
        return dict(status="waiting_for_peer", pending=[], requests={}, unconfirmed=[])
    _require(len(joined) == 2, "pair_not_joined")
    if action in ("status", "wait"):
        # Derive display text on read. A receipt alone cannot prove activity.
        now = time.time()
        for rid, job in jobs.items():
            decision = events[rid, "request"].get("tp_decision")
            expired = False
            if decision is not None and job["state"] == "received":
                _require(type(decision) is dict and type(decision.get("expires_at")) is int,
                         "corrupt_mailbox")
                expired = now >= decision["expires_at"]
            job["label_ja"] = direct_sync.label(job) or handoff_label(job["state"], expired=expired)
            if job.get("updates"):
                job["update_hold"] = direct_sync.blocked(job)
        return dict(status="paired", requests=jobs, hub_profile=joined[_HUB].get("tp_profile"),
                    direct_supported=direct_sync.supported(joined),
                    update_pending=[rid for rid, job in jobs.items()
                                    if role == _TP and direct_sync.needs_attention(job)],
                    unconfirmed=[rid for rid, job in jobs.items() if job["state"].startswith("taking_")],
                    pending=[rid for rid, job in jobs.items() if job["recipient"] == role])

    rid = req["request_id"]
    job = jobs.get(rid)
    if action == "worker":
        return worker_control.observe(log, job, events, req)
    if action in direct_sync.FIELDS:
        return direct_sync.operate(log, job, joined, events, action, req)
    if action == "receive-stop":
        # Only a Hub-originated stop can be claimed here. Commit the normal
        # take and ack together so an interrupted command cannot lose a receipt.
        _require(job and events.get((rid, "stop"), {}).get("sender") == _HUB, "stop_required")
        if job["state"] in ("stop_received", "stop_confirmed"):
            return dict(status=job["state"], duplicate=True)
        _require(job["state"] == "stop_requested", "stop_claim_unconfirmed")
        delivery = _operate(log, pair, role, "take", req)
        _require(delivery["kind"] == "stop", "stop_required")
        return _operate(log, pair, role, "ack", dict(req, receipt=delivery["receipt"]))
    event = dict(pair=pair, sender=role, kind=action, request_id=rid)
    if action == "request":
        _require(rid in jobs or rid not in ids, "request_conflict")
    if action in ("request", "reply"):
        event["text"] = req["text"]
    if action == "ack":
        claim = events.get((rid, "take"))
        _require(claim and claim["sender"] == role
                 and hmac.compare_digest(claim["receipt_hash"], digest(req["receipt"].encode())),
                 "invalid_receipt")
        event["receipt_hash"] = claim["receipt_hash"]
        if events.get((rid, "ack")) in (event, dict(event, track_workers=True)):
            return dict(status=job["state"], duplicate=True)
        _require(job["state"].startswith("taking_"), "receipt_superseded")
    elif action != "take" and (rid, action) in events:
        _require(events[rid, action] == event, "message_conflict")
        return dict(status=job["state"], duplicate=True)
    if action == "request":
        _require(len(ids) < 128, "mailbox_full")
    new = _transition(job, action, role)
    result = dict(status=new["state"], duplicate=False)
    if action == "take":
        # Delivery and acknowledgement are separate. A crash after commit
        # leaves an unconfirmed claim, never an automatic second delivery.
        result["receipt"] = secrets.token_hex(32)
        event["receipt_hash"] = digest(result["receipt"].encode())
        source = {"pending": "request", "answered": "reply", "stop_requested": "stop"}[job["state"]]
        result["kind"] = source
        if source != "stop":
            result["text"] = events[rid, source]["text"]
    # A trusted local client can bind a decision to the first transition.
    # This is never populated from the public mailbox input. Duplicate
    # deliveries return above, so a lost response cannot renew a decision.
    if before_append is not None:
        before_append(log.events, event, result)
    # Only the original, timely, TP-approved Hub receipt enables two-role
    # tracking. Neither old histories nor ordinary requests acquire it on read.
    if (action == "ack" and result.get("owner_approval", {}).get("delegate_once") is True
            and worker_control.enabled(joined)):
        event["track_workers"] = True
    if request_guard is not None:
        _require(action == "request", "invalid_action")
        request_guard(joined, jobs)
    log.append(event)
    return result


@contextmanager
def _bound_journal(root, data, sessions, *, create=False, defer_save=False):
    """Never reset delivery history if the original database was replaced."""
    folder = root / PRIVATE / "inbox"
    with journal(folder, purpose="mailbox", create=create) as log:
        stat = (folder / "mailbox.sqlite3").lstat()
        identity = digest(encode([data["binding"], stat.st_dev, stat.st_ino]))
        if create:
            _require(not log.events and "mailbox" not in data, "unexpected_mailbox")
            data["mailbox"] = identity
            if not defer_save:
                connect._save(sessions, data)
        _require(data.get("mailbox") == identity, "mailbox_changed")
        yield log


def _once(root, action, req, actor, *, before_append=None, request_guard=None):
    preparing = action == "init"
    with connect._registry(root, write=preparing or action == "join") as (data, config, stopped, sessions, check):
        if preparing:
            # Install storage before the user opens a Hub. No peer or text consent
            # can be inferred from a notification-only registration.
            connect._update(data, config, stopped, "resume", actor)
        else:
            pair = _pair(data, config, stopped, actor)
        role = actor["role"]
        if data.get("manual_setup", {}).get("stage"):
            # Stage requests and reports are generated inside stage transactions.
            _require(action not in ("request", "reply", "direct", "worker"), "stage_protocol_required")
        if action == "plan":
            check()
            return dict(status="plan", pair_id=pair, scope="local_text_only",
                        peer_registration_id=data["roles"][_OTHER[role]]["id"])
        _require(preparing or req["pair_id"] == pair, "pair_changed")
        first = "mailbox" not in data
        _require(not first or preparing or action == "join", "pair_not_joined")
        # A generated Hub may outlive a managed upgrade. Recheck the active
        # selection at delivery time, releasing the shared lock between polls.
        from .session_release import guard
        recovery = action in ("status", "reply", "stop", "take", "ack", "stopped", "worker",
                              "read-update", "ack-update", "confirm-stop", "receive-stop")
        with guard(root, data, recovery) as retired, _bound_journal(root, data, sessions, create=first) as log:
            if retired and role == _HUB and action in ("take", "ack"):
                _, jobs, _, _ = _snapshot(log, pair)
                _require(jobs.get(req["request_id"], {}).get("state") in
                         ("stop_requested", "taking_stop", "stop_received"), "retired_project")
            if preparing:
                check()
                connect._update(data, config, stopped, "resume", actor)
                peer = connect._update(data, config, stopped, "status",
                                       dict(project_id=actor["project_id"], role=_HUB))
                return dict(status="initialized" if first else "ready", scope="storage_only",
                            hub_registration=peer["status"], entries=len(log.events))
            try:
                # Check the live listener and other jobs inside the same
                # transaction as the post. A prior CLI report cannot authorize it.
                guard = partial(request_guard, data, sessions) if request_guard else None
                reply = _operate(log, pair, role, action, req, before_append, request_guard=guard)
            except (KeyError, AttributeError, TypeError):
                raise Hold("corrupt_mailbox", "mailbox") from None
            check()
            _require(_pair(data, config, stopped, actor) == pair, "pair_changed")
        # A conflicting notice must be committed before reporting the hold.
        if action == "direct" and reply["status"] == "hold":
            raise Hold(reply["reason"], "direct")
        return reply


def _changes(root):
    """Wake-up hints only. Always validate again before returning a result."""
    local = root / PRIVATE
    watched = (local / "inbox/mailbox.sqlite3", local / "sessions/connect.json",
               local / "state", local / "binding.json", root / CONFIG)
    try:
        return tuple((info.st_ino, info.st_ctime_ns) for info in
                     (path.lstat() for path in watched))
    except OSError:
        return None


def execute(root, action, request, *, idle_watch=False):
    actor = _validate(action, request)
    until = time.monotonic() + request.get("seconds", 0)
    while True:
        # Take the snapshot before reading, so a concurrent post cannot be missed.
        before = _changes(root) if idle_watch and action == "wait" else None
        result = _once(root, action, request, actor)
        if action != "wait" or result["pending"] or result.get("update_pending"):
            break
        left = until - time.monotonic()
        if left <= 0:
            result["status"] = "timeout"
            break
        # Avoid Git subprocesses and full journal replay twice a second while
        # idle. Periodically recheck even on filesystems with coarse timestamps.
        recheck = min(until, time.monotonic() + 15)
        while True:
            time.sleep(min(0.5, left))
            left = recheck - time.monotonic()
            if left <= 0 or before is None or before != _changes(root):
                break
    return dict(schema_version=1, project_id=actor["project_id"], role=actor["role"],
                request_id=request.get("request_id"), launch_authorized=False,
                external_identity_verified=False, **result)
