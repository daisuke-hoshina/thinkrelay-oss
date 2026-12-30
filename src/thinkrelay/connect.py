"""Local notifications for a selected receiving session. No task text or launch authority."""

from contextlib import contextmanager
import hmac
import fcntl
import json
import os
import re
import secrets
import time

from .adapter import digest, encode
from .project import CONFIG, PRIVATE, _checkout, _create, _directory, _entry, _read, _verify
from .project_config import parse_config
from .validation import Hold, fields, identifier


_FILE = "connect.json"
_RECEIVER = ("session_id", "key")
_TARGET = ("registration_id",)
_ACTIONS = {
    "plan": (*_RECEIVER, "expires_at"),
    "register": (*_RECEIVER, "expires_at", "approval"),
    "status": (),
    "notify": (*_TARGET, "notice_id"),
    "resume": (*_TARGET, *_RECEIVER),
    "wait": (*_TARGET, *_RECEIVER, "seconds"),
    "ack": (*_TARGET, *_RECEIVER, "notice_id"),
    "revoke": _TARGET,
}


def _require(ok, reason):
    if not ok:
        raise Hold(reason, "connect")


def _load(folder, binding):
    if _entry(folder, _FILE) is None:
        return dict(schema_version=1, binding=binding, revision=0, roles={})
    raw = _read(folder, _FILE, private=True)
    try:
        record = json.loads(raw)
        data = record["data"]
        _require(encode(record) == raw and record["digest"] == digest(encode(data))
                 and data["binding"] == binding and data["schema_version"] == 1
                 and type(data["revision"]) is int and type(data["roles"]) is dict,
                 "invalid_registration_store")
        return data
    except (ValueError, TypeError, KeyError, RecursionError):
        raise Hold("invalid_registration_store", "connect") from None


def _save(folder, data):
    data["revision"] += 1
    raw = encode(dict(data=data, digest=digest(encode(data))))
    _require(len(raw) <= 65536, "registration_store_full")
    temporary = ".connect-" + secrets.token_hex(16)
    _create(folder, temporary, raw)
    os.replace(temporary, _FILE, src_dir_fd=folder, dst_dir_fd=folder)
    os.fsync(folder)


def _validate(action, request):
    _require(action in _ACTIONS, "invalid_action")
    fields(request, "connect", "project_id", "role", *_ACTIONS[action])
    for k in ("role", "session_id", "notice_id", "registration_id"):
        if k in request:
            _require(identifier(request[k]), "invalid_identity")
    for k in ("key", "approval"):
        if k in request:
            _require(type(request[k]) is str and re.fullmatch("[a-f0-9]{64}", request[k]),
                     "invalid_proof")
    if action == "wait":
        _require(type(request["seconds"]) is int and 1 <= request["seconds"] <= 30, "invalid_wait")
    if action == "notify":
        _require(not request["notice_id"].startswith("relay."), "reserved_notice")


def _update(data, config, stopped, action, req, *, manual=False):
    role = req["role"]
    _require(req["project_id"] == config["project_id"] and role in config["roles"], "wrong_target")
    profile = config["roles"][role]
    policy = digest(encode(config))
    current = data["roles"].get(role)
    now = time.time()
    # A live, mutually enrolled pair can outlast the notification deadline
    # only for the local mailbox. Never extend a route, notice or job approval.
    linked = (manual and action in ("status", "resume") and role in ("hub", "thinking_partner")
              and "manual_session" in data["roles"].get("hub", {}))
    if linked:
        from .manual_session import active
        live = active(data)
    if action == "status":
        if not current:
            return dict(status="unregistered")
        valid = (not stopped and current["policy"] == policy
                 and (live if linked else current["expires_at"] > now))
        return dict(status="registered" if valid else "inactive", registration_id=current["id"],
                    adapter=current["adapter"], expires_at=current["expires_at"],
                    pending=sum(not ack for ack in current["notices"].values()),
                    acknowledged=sum(current["notices"].values()))
    if action in ("plan", "register"):
        _require(not stopped, "project_stopped")
        _require(not current, "already_registered")
        expires = req["expires_at"]
        _require(type(expires) is int and now < expires <= now + 86400, "invalid_expiry")
        session = digest(req["session_id"].encode())
        key = digest(req["key"].encode())
        _require(all(r["session"] != session and r["key"] != key for r in data["roles"].values()),
                 "session_in_use")
        entry = dict(session=session, key=key, policy=policy, adapter=profile["adapter"],
                     expires_at=expires, notices={})
        approval = digest(encode(["connect-v1", data["binding"], data["revision"], role, entry]))
        if action == "plan":
            return dict(status="plan", approval=approval, adapter=entry["adapter"], expires_at=expires,
                        session_fingerprint=session, scope="notice_ids_only")
        _require(hmac.compare_digest(req["approval"], approval), "registration_plan_changed")
        entry["id"] = secrets.token_hex(16)
        data["roles"][role] = entry
        return dict(status="registered", registration_id=entry["id"])

    _require(current and current["id"] == req["registration_id"], "stale_registration")
    notices = current["notices"]
    if action == "revoke":
        del data["roles"][role]
        return dict(status="revoked", pending=sum(not ack for ack in notices.values()))
    _require(not stopped, "project_stopped")
    _require(current["policy"] == policy, "registration_plan_changed")
    if linked:
        _require(live, "hub_session_ended")
    else:
        _require(now < current["expires_at"], "registration_expired")
    if action == "route":
        # Internal plan check. Include possible revision 1, but count a replay once.
        _require(req["policy"] == policy and current["expires_at"] >= req["expires_at"],
                 "notification_target_unverified")
        _require(len(set(notices) | req["events"]) <= 64, "notice_limit")
        return dict(status="bound")
    if action == "notify":
        name = req["notice_id"]
        if name in notices:
            return dict(status="acknowledged" if notices[name] else "pending", duplicate=True)
        _require(len(notices) < 64 and len(name) <= 64, "notice_limit")
        notices[name] = False
        return dict(status="pending", duplicate=False)
    _require(hmac.compare_digest(current["session"], digest(req["session_id"].encode()))
             and hmac.compare_digest(current["key"], digest(req["key"].encode())), "receiver_mismatch")
    if action == "ack":
        name = req["notice_id"]
        _require(name in notices, "unknown_notice")
        duplicate = notices[name]
        notices[name] = True
        return dict(status="acknowledged", duplicate=duplicate)
    return dict(status="connected", pending=sorted(k for k, ack in notices.items() if not ack))


@contextmanager
def _registry(root, *, write, new_connection=False):
    """Pin a checkout and its registrations for one local transaction."""
    with _checkout(root) as (directory, git):
        raw = _read(directory, CONFIG)
        config = parse_config(raw)
        stopped = _verify(directory, git, config["project_id"])
        with _directory(directory, PRIVATE) as area, _directory(area, "sessions") as sessions:
            # A waiting reader and a notifying writer can enter the project together.
            # Serialize the registry only, never sleeping between polls with a lock.
            lock = fcntl.LOCK_EX if write else fcntl.LOCK_SH
            until = time.monotonic() + 1
            while True:
                try:
                    fcntl.flock(sessions, lock | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    _require(time.monotonic() < until, "sessions_busy")
                    time.sleep(0.01)
            binding = digest(_read(area, "binding.json", private=True))
            data = _load(sessions, binding)

            def recheck():
                _require(raw == _read(directory, CONFIG)
                         and stopped == _verify(directory, git, config["project_id"]), "project_changed")

            if new_connection and "manual_setup" in data:
                from .session_release import guard
                with guard(root, data, recovery=False):
                    yield data, config, stopped, sessions, recheck
            else:
                yield data, config, stopped, sessions, recheck


def _once(root, action, request, *, before_ack=None):
    write = action in ("register", "revoke", "notify", "ack")
    with _registry(root, write=write) as (data, config, stopped, sessions, recheck):
        if before_ack is not None:
            # A competing writer may have delayed us. Recheck the local
            # reservation after taking the lock, before changing the receipt.
            _require(action == "ack", "invalid_action")
            before_ack()
        result = _update(data, config, stopped, action, request)
        recheck()
        if write and not result.get("duplicate"):
            _save(sessions, data)
    return dict(schema_version=1, project_id=config["project_id"], role=request["role"],
                launch_authorized=False, external_identity_verified=False, **result)


def owner_ack(root, request, recheck):
    """Local owner only. The check is trusted code, never supplied by a sender."""
    _validate("ack", request)
    _require(callable(recheck), "invalid_action")
    return _once(root, "ack", request, before_ack=recheck)


def execute(root, action, request):
    _validate(action, request)
    if action != "wait":
        return _once(root, action, request)
    deadline = time.monotonic() + request["seconds"]
    while True:
        result = _once(root, action, request)
        if result["pending"]:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return dict(result, status="timeout")
        time.sleep(min(0.5, remaining))


# Notifications report milestones only. They never grant permission or transport a job.
_HUB_EVENTS = {
    "briefs": "hub", "implementation": "implementation", "test": "test",
    "collected-implementation": "hub", "collected-test": "hub",
    "review-0": "reviewer", "reviewed-0": "thinking_partner",
    "fix": "implementation", "collected-fix": "hub",
    "review-1": "reviewer", "reviewed-1": "thinking_partner",
}


def hub_routes(root, config, request):
    routes = request["notifications"]
    _require(isinstance(routes, dict) and routes and set(routes) <= set(_HUB_EVENTS.values())
             and type(request["expires_at"]) is int, "invalid_notifications")
    project = config["project_id"]
    _require(all(type(value) is str and re.fullmatch("[0-9a-f]{32}", value)
                 for value in routes.values()), "invalid_notifications")
    events = {}
    for stage, role in _HUB_EVENTS.items():
        if role in routes:
            token = digest(encode(["hub-v1", project, request["request_id"], stage, role, routes[role]]))
            events[stage] = dict(role=role, notice_id="relay." + token[:56])
    for role, target in routes.items():
        notices = {event["notice_id"] for event in events.values() if event["role"] == role}
        try:
            _once(root, "route", dict(project_id=project, role=role, registration_id=target,
                                      policy=digest(encode(config)), expires_at=request["expires_at"],
                                      events=notices))
        except Hold as exc:
            if exc.args[0] in ("stale_registration", "registration_expired", "registration_plan_changed"):
                raise Hold("notification_target_unverified", "connect") from None
            raise
    return dict(scope="notice_ids_only", registrations=dict(routes), events=events)


def hub_notify(root, plan, stage):
    """Use only the destination and opaque ID already bound into the Hub approval."""
    route = plan["notifications"]
    event = route["events"][stage]
    role = event["role"]
    _require(_HUB_EVENTS.get(stage) == role, "wrong_target")
    return _once(root, "notify", dict(project_id=plan["project_id"], role=role,
                                     registration_id=route["registrations"][role],
                                     notice_id=event["notice_id"]))
