"""Bind one authorized Codex compression to independent app-server notifications."""

import fcntl
from pathlib import Path
import time

from . import project, project_hooks as hooks, resume_cli
from .cli import _decode
from .continuity_store import digest
from .validation import Hold, identifier


_LIMIT = 1024 * 1024
_WAIT = 3.0


def _require(ok, reason):
    if not ok:
        raise Hold(reason, "codex.recovery")


def _name(receipt):
    return "codex-turn-" + str(receipt["proposal"]["generation"])


def _read(state, receipt):
    name = _name(receipt)
    _require(not project._entry(state, name + "-conflict"), "turn_conflict")
    if not project._entry(state, name):
        return None
    raw = project._read(state, name, private=True)
    turn = _decode(raw, "turn")
    _require(isinstance(turn, dict) and identifier(turn.get("id"))
             and raw == _record(receipt, turn["id"]), "turn_unverified")
    return turn["id"]


def _record(receipt, turn):
    return hooks._json(dict(id=turn, seal=digest([receipt["approval"], turn])))


def _bind(root, expected, turn):
    with hooks._project(root, "codex") as info:
        receipt = hooks._inventory(root, info)["codex"][2]
        _require(receipt == expected, "hook_config_changed")
        state = info[2]
        deadline = time.monotonic() + 1
        while True:
            try:
                fcntl.flock(state, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                _require(time.monotonic() < deadline, "observer_busy")
                time.sleep(0.01)
        previous = _read(state, receipt)
        name = _name(receipt)
        if previous is None:
            project._create(state, name, _record(receipt, turn))
        elif previous != turn:
            # No selection by recency. A second compression needs a new approval.
            project._create(state, name + "-conflict", b"conflict\n")
            raise Hold("turn_conflict", "codex.recovery")
        _require(_read(state, receipt) == turn, "turn_unverified")


def resolve(state, receipt, data, stage, event):
    """Only watch can bind a turn. The Hook must never register its own input."""
    compact = stage in ("pre", "post")
    deadline = time.monotonic() + (_WAIT if compact else 0)
    lock = fcntl.LOCK_EX if compact else fcntl.LOCK_SH
    while True:
        try:
            fcntl.flock(state, lock | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            try:
                observed = _read(state, receipt)
                turn = data["turn_id"] or observed
                # A second compression must never revive an earlier boundary,
                # even after the independent observer has exited.
                # PostCompact may be the only evidence if PreCompact was lost.
                if compact and turn and (event["turn_id"] != turn
                                         or event["trigger"] != data["trigger"]):
                    project._create(state, _name(receipt) + "-conflict", b"conflict\n")
                    raise Hold("turn_conflict", "codex.recovery")
            finally:
                fcntl.flock(state, fcntl.LOCK_UN)
            if turn is not None:
                break
            if stage == "resume" and event.get("source") == "resume" and "turn_id" not in event:
                return None, None
        _require(time.monotonic() < deadline, "turn_unconfirmed")
        time.sleep(0.02)
    return turn, digest([receipt["approval"], turn])


def _turn(packet, session, current):
    _require(isinstance(packet, dict), "invalid_notification")
    method = packet.get("method")
    if method not in ("turn/started", "turn/completed", "hook/started"):
        return current, False
    params = packet.get("params")
    _require("id" not in packet and isinstance(params, dict), "invalid_notification")
    if params.get("threadId") != session:
        return current, False
    if method in ("turn/started", "turn/completed"):
        turn = params.get("turn")
        _require(isinstance(turn, dict) and identifier(turn.get("id")), "invalid_turn")
        if method == "turn/completed":
            _require(current in (None, turn["id"]), "turn_order")
            return None, False
        _require(current in (None, turn["id"]) and turn.get("status") == "inProgress", "invalid_turn")
        return turn["id"], False
    run = params.get("run")
    _require(isinstance(run, dict), "invalid_notification")
    if run.get("eventName") != "preCompact":
        return current, False
    _require(identifier(current) and params.get("turnId") == current
             and run.get("status") == "running" and run.get("source") == "project"
             and run.get("handlerType") == "command", "unverified_compact_turn")
    return current, True


def watch(root, stream):
    """Consume a dedicated copy of trusted JSONL notifications, never a Hook's stdin."""
    with hooks._project(root, "codex") as info:
        receipt = hooks._inventory(root, info)["codex"][2]
        _require(receipt is not None and hooks._automatic(receipt["proposal"]),
                 "automatic_recovery_disabled")
        config = Path(project.PRIVATE) / receipt["proposal"]["config"]
        _, data = resume_cli._trusted(root, config, dynamic=True)
        _require(data["turn_id"] is None, "fixed_turn")
        session = data["binding"]["session_id"]
    # No project lock while waiting for the independent event stream.
    current = None
    bound = False
    try:
        while line := stream.readline(_LIMIT + 1):
            _require(len(line) <= _LIMIT and line.endswith(b"\n"), "invalid_notification")
            current, compact = _turn(_decode(line, "notification"), session, current)
            if compact:
                _bind(root, receipt, current)
                bound = True
    except (OSError, ValueError, AttributeError):
        raise Hold("unreadable_notifications", "codex.recovery") from None
    return dict(status="bound" if bound else "idle", launch_authorized=False)
