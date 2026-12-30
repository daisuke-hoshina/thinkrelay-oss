"""Two disposable CLI owners, independent projects, one synthetic generation signal."""

from contextlib import ExitStack
from datetime import UTC, datetime
import os
from pathlib import Path
import re
import secrets
import select
import subprocess
import sys
import tempfile
import time

from . import connect, control_demo
from .governance import Governance
from .ledger import Ledger
from .native_lifecycle import Intake, manage
from .native_owner import Receiver
from .native_rotation import _stop
from .native_runtime import _JOB, _command, _peer, _require
from .validation import Hold

_FAILED = "native_owner_unverified"


def _register(root, project_id, tool, session, current, intake):
    """Synthetic receiver and private ledger for the disposable checkout only."""
    role = "hub" if tool == "claude-code" else "implementation"
    choice = dict(project_id=project_id, role=role, session_id=session, key=secrets.token_hex(32),
                  expires_at=int(time.time()) + 120)
    preview = connect.execute(root, "plan", choice)
    _require(preview["adapter"] == tool and current() == session, _FAILED)
    registered = connect.execute(root, "register", dict(choice, approval=preview["approval"]))
    ledger = Ledger(control_demo._registry(root, project_id), control_demo._source("h", project_id),
                    create=True)
    return Receiver(Governance(ledger), role, tool, registered["registration_id"], session,
                    choice["key"], current, intake)


def _reserve(receiver, label):
    """Each lab decision is for one zero-cost local receipt. No inference grant."""
    ledger = receiver.gate.ledger
    partner = control_demo._source("p", ledger.project_id)
    notice = secrets.token_hex(32)
    scope = receiver.scope(label, notice)
    deadline = datetime.fromtimestamp(int(time.time()) + 60, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    ledger.receive(dict(
        schema_version=1, project_id=ledger.project_id, request_id=label, message_id=label,
        kind="request", sender="p", recipient="h", reply_to=None, sent_at=ledger._time(),
        payload=dict(scope_ref="src", task_ids=[receiver.role], review_required=False,
                     goal_ref="local-receipt", criteria_ref="ack", exclusions_ref="offline",
                     policy_ref="local", spec_ref=scope["data_ref"], deadline=deadline),
    ), partner)
    decision = dict(scope, decision_id=label, source_ref="fixture-" + label, kind="approved",
                    actor="h", cases=["ack"], limit=1, budget=0, max_cost=0,
                    expires_at=deadline, stop_rule="finish_inflight")
    receiver.gate.record(partner, decision)
    run = receiver.gate.reserve(label, dict(scope, case="ack", cost=0, attempt=1))
    accept = receiver.bind(label, run["run_id"])
    sent = connect.execute(Path(ledger.project["root"]), "notify", dict(receiver.address, notice_id=notice))
    _require(sent["status"] == "pending" and not sent["duplicate"], _FAILED)
    return notice, accept


def _refused(accept, notice, reason):
    try:
        accept(notice)
    except Hold as exc:
        _require(exc.args[0] == reason, _FAILED)
    else:
        raise Hold(_FAILED, "native")


def _incoming():
    value = sys.stdin.buffer.read(64)
    _require(re.fullmatch(b"[0-9a-f]{64}", value), _FAILED)
    return value.decode("ascii")


def exercise(tool, process, session, project_id, verify_session):
    """Child side. The parent has no RPC client, project files or registration key."""
    def current():
        _peer(process, tool)
        verify_session()
        return session

    folder = Path("/run/owner")
    _require(os.statvfs(folder).f_flag & os.ST_RDONLY, _FAILED)
    receiver = _register(_JOB, project_id, tool, session, current, Intake(folder))
    first, accept = _reserve(receiver, "first")
    os.write(1, first.encode("ascii"))
    _refused(accept, _incoming(), "native_wrong_notice")
    _require(receiver.gate.status("first")["used"] == 0, _FAILED)
    _require(accept(_incoming()) == dict(status="acknowledged", launch_authorized=False), _FAILED)
    _refused(accept, _incoming(), "native_reservation_unverified")
    completed = receiver.gate.status("first")
    _require(completed["used"] == 1 and completed["runs"][0]["state"] == "verified", _FAILED)

    for label in ("rotation", "restart"):
        pending, accept = _reserve(receiver, label)
        os.write(1, pending.encode("ascii"))
        _refused(accept, _incoming(), "native_owner_unavailable")
        _require(receiver.gate.status(label)["used"] == 0, _FAILED)
        os.write(1, pending.encode("ascii"))
        _refused(accept, _incoming(), "login_changed")
        _require(receiver.gate.status(label)["used"] == 0, _FAILED)
        receiver.gate.revoke(control_demo._source("p", project_id), label, "fixture-" + label)

    fresh, accept = _reserve(receiver, "fresh")
    os.write(1, fresh.encode("ascii"))
    _require(accept(_incoming()) == dict(status="acknowledged", launch_authorized=False), _FAILED)
    _require(receiver.gate.status("fresh")["runs"][0]["state"] == "verified", _FAILED)
    status = connect.execute(_JOB, "status", dict(project_id=project_id, role=receiver.role))
    _require(status["acknowledged"] == status["pending"] == 2 and current() == session, _FAILED)
    _require(connect.execute(_JOB, "revoke", receiver.address)["pending"] == 2, _FAILED)


def _read_id(child, deadline):
    data = bytearray()
    while len(data) < 64:
        left = deadline - time.monotonic()
        _require(left > 0 and select.select([child.stdout], [], [], left)[0], _FAILED)
        chunk = child.stdout.read(64 - len(data))
        _require(chunk, _FAILED)
        data.extend(chunk)
    _require(re.fullmatch(b"[0-9a-f]{64}", data), _FAILED)
    return bytes(data)


def run(tool, binary_fd):
    """Parent side. Only fixed-size opaque IDs go to the two independent receivers."""
    with tempfile.TemporaryDirectory(dir="/tmp") as directory, ExitStack() as stack:
        folder = Path(directory)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        command = _command(tool, binary_fd, mode="owner", fixture_fd=fd)
        deadline = time.monotonic() + 40
        children = []
        seen = set()

        def read_new():
            values = [_read_id(child, deadline) for child in children]
            _require(len(set(values)) == 2 and not seen.intersection(values), _FAILED)
            seen.update(values)
            return values

        def send(values):
            for child, value in zip(children, values, strict=True):
                _require(child.stdin.write(value) == 64, _FAILED)

        def check_closed(values):
            send(values)
            return [_read_id(child, deadline) for child in children] == values

        owner = stack.enter_context(ExitStack())
        refresh = owner.enter_context(manage(folder))
        refresh(lambda: True)
        for _ in range(2):
            child = stack.enter_context(subprocess.Popen(
                command, pass_fds=(binary_fd, fd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env={}, cwd="/", bufsize=0))
            stack.callback(_stop, child)
            children.append(child)

        first = read_new()
        for index, child in enumerate(children):
            # A misrouted notice, the right notice, and a replay of the same notice.
            _require(child.stdin.write(first[1-index] + first[index] * 2) == 192, _FAILED)
        rotation = read_new()
        refresh(lambda: check_closed(rotation))
        send(rotation)
        restart = read_new()
        owner.close()
        _require(check_closed(restart), _FAILED)
        refresh = owner.enter_context(manage(folder))
        refresh(lambda: True)
        send(restart)
        send(read_new())
        for child in children:
            output, _ = child.communicate(timeout=max(0.01, deadline - time.monotonic()))
            _require(child.returncode == 0 and output == b"initialized\n", _FAILED)
