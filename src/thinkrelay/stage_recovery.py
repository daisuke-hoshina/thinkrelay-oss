"""One-way, separately approved receipt of replies stranded in an existing Hub.

The old invitation, request, and stage ledger are immutable. A new time limit
covers only this data transfer, even if the old execution authority expired.
The same OS owner and local TP integration are trusted, as for stage.issue.
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import time

from . import candidate, direct_sync, manual, session_folder, session_setup, stage
from .adapter import digest, encode
from .continuity_store import journal
from .project import _create, _directory
from .stage_policy import head, require
from .validation import Hold, fields, identifier


def _location(state):
    return Path.home() / ("ThinkRelay-Recovery-" + digest(encode(state.plan))[:24])


@contextmanager
def _held(root, actor, rid):
    require(identifier(rid), "invalid_request")
    with stage._session(root, actor, recovery=True) as (log, data, _):
        state = stage._Stage(root, log, actor, rid)
        require(state.job["state"] == "received" and not direct_sync.blocked(state.job)
                and state.hold in ("unknown", "effort_unobserved") and not state.running
                and not state.target and not state.verdict
                and state.detail.get("reasons", [state.hold]) == [state.hold], "recovery_unavailable")
        setup = data["manual_setup"]
        invite = session_setup._invite(actor["project_id"], setup["partner"])
        folder = session_folder.verify(root, actor["project_id"], invite, setup["stamp"])
        head(root, state.scope["base"])
        yield state, folder, invite


def _scope(state, slots, expires_at):
    require(type(slots) is list and 1 <= len(slots) <= 6 and all(identifier(s) for s in slots)
            and len(slots) == len(set(slots)) and type(expires_at) is int, "invalid_recovery")
    eligible = state.started.keys() - state.results.keys() - state.archived.keys() - {"reviewer", "hub"}
    require(set(slots) <= eligible, "reply_not_pending")
    return dict(protocol="desktop-return-v1", project=state.plan["project"], pair=state.plan["pair"],
                request_id=state.plan["request_id"], plan_digest=digest(encode(state.plan)),
                base=state.scope["base"], expires_at=expires_at, max_returns=1,
                slots={s: dict(task_ref=state.started[s], files=state.scope["roles"][s]["write"])
                       for s in sorted(slots)}, execution_authorized=False, retry=False,
                normal_subscription_only=True, extra_cost_limit=0, destination="local_quarantine",
                sender="original_hub", status="unverified")


def _deadline(expires_at):
    require(time.time() < expires_at <= time.time() + 1800, "recovery_expired")


def propose(root, partner, rid, slots, *, expires_at):
    """No side effects. Show the full transfer scope and helper exception to the owner."""
    require(partner["role"] == "thinking_partner", "wrong_role")
    with _held(root, partner, rid) as (state, _, _):
        plan = _scope(state, slots, expires_at)
        _deadline(expires_at)
        return plan


_LAUNCHER = '''#!/usr/bin/python3 -IBS
import hashlib, os, stat, sys
from pathlib import Path
try:
    os.umask(0o077)
    here = Path({location!r})
    folder = Path({folder!r})
    archive = here / "receiver.zip"
    if (len(sys.argv) != 1 or not sys.flags.isolated or not sys.flags.no_site
            or Path.cwd() != folder or Path(__file__).resolve() != here / "receive"
            or archive.resolve() != archive or not stat.S_ISREG(archive.lstat().st_mode)
            or hashlib.sha256(archive.read_bytes()).hexdigest() != {pin!r}):
        raise ValueError()
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    os.environ.clear()
    os.environ.update(HOME=str(folder.parent), PATH="/usr/bin:/bin", LANG="C.UTF-8")
    sys.path.insert(0, str(archive))
    from thinkrelay import manual, stage_recovery
    if not manual.__file__.startswith(str(archive) + "/"):
        raise ValueError()
    sys.exit(manual.output(lambda: stage_recovery.receive(Path({root!r}), {project!r}, {invite!r},
        session, {rid!r}, {grant!r}, sys.stdin)))
except Exception:
    print('{{"status":"hold","reason":"receiver_unverified"}}')
    sys.exit(2)
'''


def prepare(root, partner, rid, slots, *, approved, decision_id, normal_only, workers_ended):
    """Trusted TP only. No new grant on retry, no authority to execute any files."""
    require(partner["role"] == "thinking_partner" and identifier(decision_id)
            and type(approved) is dict, "missing_decision")
    require(normal_only is True and workers_ended is True, "recovery_unverified")
    with _held(root, partner, rid) as (state, folder, invite):
        plan = _scope(state, slots, approved.get("expires_at"))
        require(encode(approved) == encode(plan), "decision_mismatch")
        _deadline(plan["expires_at"])
        ref = digest(encode(["manual-v1", plan["project"], decision_id]))
        require(not any(e.get("decision_ref") == ref for e in state.log.events), "decision_used")
        location = _location(state)
        manual.check_location(root, location)
        require(not os.path.lexists(location), "recovery_exists")
        bundle = session_folder._package()
        grant = dict(plan=plan, decision_ref=ref, pin=digest(bundle))
        launcher = _LAUNCHER.format(location=str(location), folder=str(folder), pin=grant["pin"],
                                    project=plan["project"], invite=invite, rid=rid, root=str(root),
                                    grant=digest(encode(grant))).encode()
        location.mkdir(mode=0o700)
        (location / "store").mkdir(mode=0o700)
        with journal(location / "store", create=True) as store:
            store.append(dict(kind="approved", grant=grant, launcher=digest(launcher)))
        with _directory(None, location) as fd:
            _create(fd, "receiver.zip", bundle)
            _create(fd, "receive", launcher)
            os.chmod("receive", 0o700, dir_fd=fd)
            os.fsync(fd)
        return dict(status="prepared", receiver=str(location / "receive"), expires_at=plan["expires_at"],
                    execution_authorized=False, send_authorized=False)


@contextmanager
def _store(state):
    location = _location(state)
    session_folder._stamp(location, 0o700, directory=True)
    with journal(location / "store") as store:
        require(1 <= len(store.events) <= 3, "invalid_recovery_store")
        auth = store.events[0]
        require(auth["kind"] == "approved", "invalid_recovery_store")
        grant = auth["grant"]
        plan = grant["plan"]
        frozen = _scope(state, list(plan["slots"]), plan["expires_at"])
        require(encode(frozen) == encode(plan), "recovery_changed")
        for name, mode, expected in (("receive", 0o700, auth["launcher"]),
                                     ("receiver.zip", 0o600, grant["pin"])):
            path = location / name
            session_folder._stamp(path, mode)
            require(digest(path.read_bytes()) == expected, "receiver_changed")
        yield store, grant


def _decode(stream):
    def unique(items):
        require(len(items) == len(dict(items)), "duplicate_field")
        return dict(items)
    raw = stream.read(1048577)
    require(len(raw.encode()) <= 1048576, "recovery_too_large")
    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise Hold("invalid_input", "stage_recovery") from None


def receive(root, project, invite, session, rid, grant_hash, stream):
    """Entry point from the original conversation only. Never return source text."""
    actor = manual._actor(root, project, invite, session, enroll=False)
    hub = manual.attach(root, actor)
    data = _decode(stream)
    fields(data, "recovery", "request_id", "returns")
    require(data["request_id"] == rid, "request_mismatch")
    with _held(root, hub, rid) as (state, folder, expected), _store(state) as (store, grant):
        require(Path.cwd() == folder and invite == expected and digest(encode(grant)) == grant_hash,
                "wrong_receiver")
        require(store.events[-1]["kind"] != "withdrawn", "recovery_withdrawn")
        require(len(store.events) == 1, "already_received")
        plan = grant["plan"]
        _deadline(plan["expires_at"])
        fields(data["returns"], "recovery.returns", *plan["slots"])
        files = {}
        for slot, expected in plan["slots"].items():
            reply = data["returns"][slot]
            fields(reply, "recovery.slot", "task", "files")
            require(state.task_ref(slot, reply["task"]) == expected["task_ref"], "task_changed")
            candidate._contents(reply["files"])
            require(set(reply["files"]) == set(expected["files"]), "write_out_of_scope")
            files[slot] = reply["files"]
        _deadline(plan["expires_at"])
        checksum = digest(encode(files))
        store.append(dict(kind="unverified", files=files, digest=checksum))
        return dict(status="unverified_saved", digest=checksum, execution_authorized=False)


def withdraw(root, partner, rid):
    """Revoke this transfer without changing or restarting the underlying job."""
    require(partner["role"] == "thinking_partner", "wrong_role")
    with _held(root, partner, rid) as (state, _, _), _store(state) as (store, _):
        require(len(store.events) == 1, "transfer_closed")
        store.append(dict(kind="withdrawn"))
        return dict(status="withdrawn", execution_authorized=False)


def inspect(root, partner, rid, *, collect=False):
    """Metadata by default. Only the TP may explicitly read the already stored inert text."""
    require(partner["role"] == "thinking_partner" and type(collect) is bool, "wrong_role")
    with _held(root, partner, rid) as (state, _, _), _store(state) as (store, grant):
        plan = grant["plan"]
        summary = dict(execution_authorized=False, original_hold=state.hold,
                       expires_at=plan["expires_at"], expired=time.time() >= plan["expires_at"])
        if store.events[-1]["kind"] == "withdrawn":
            require(not collect, "recovery_withdrawn")
            return dict(summary, status="withdrawn")
        if len(store.events) == 1:
            require(not collect, "reply_not_received")
            return dict(summary, status="waiting")
        entry = store.events[1]
        checksum = digest(encode(entry["files"]))
        require(entry["kind"] == "unverified" and checksum == entry["digest"], "invalid_recovery_store")
        if len(store.events) == 3:
            require(store.events[2] == dict(kind="collected", digest=checksum), "invalid_recovery_store")
        if collect and len(store.events) == 2:
            store.append(dict(kind="collected", digest=checksum))
        summary.update(status="collected_unverified" if len(store.events) == 3 else "saved_unverified",
                       digest=checksum, slots=sorted(entry["files"]))
        if collect:
            summary["files"] = entry["files"]
        return summary
