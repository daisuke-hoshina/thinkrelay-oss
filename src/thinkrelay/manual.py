"""Opt-in local exchange for two manually opened sessions. No vendor API or launch."""

from contextlib import ExitStack
import hmac
import json
import os
import re
import secrets
import sys
import time

from . import connect, mailbox, manual_approval, manual_session
from .adapter import digest, encode
from .project import _create, _entry, _read
from .validation import Hold, identifier

_TP = "thinking_partner"
_HUB = "hub"
_OPTIONS = {"disableAllHooks": True, "remoteControlAtStartup": False, "autoMemoryEnabled": False,
            "fastMode": False}


def require(ok, cause):
    if not ok:
        raise Hold(cause, "manual")


def target(project, role):
    return dict(project_id=project, role=role)


def invitation(root, owner):
    """Pin an invitation to one particular TP enrollment, without exporting its proof."""
    require(owner["role"] == _TP, "wrong_role")
    connect.execute(root, "resume", owner)
    peer = connect.execute(root, "status", target(owner["project_id"], _HUB))
    require(peer["status"] == "unregistered", "hub_already_enrolled")
    return digest(encode(["manual-v1", owner["project_id"], owner["registration_id"]]))


def _actor(root, project, invite, session, *, enroll, stage=False):
    # A local session id helps detect a different conversation. It is not a
    # signed identity. The selected directory and user opt-in are also required.
    require(identifier(session), "open_in_claude_code")
    require(re.fullmatch("[a-f0-9]{64}", invite), "invalid_invitation")
    sid = digest(encode(["manual-hub-v1", invite, session]))
    dest = target(project, _HUB)
    with connect._registry(root, write=enroll, new_connection=enroll) as (data, config, stopped, folder, recheck):
        def update(action, body):
            connect._validate(action, body)
            return connect._update(data, config, stopped, action, body, manual=True)
        tp = update("status", target(project, _TP))
        require(tp["status"] == "registered", "partner_inactive")
        current = digest(encode(["manual-v1", project, tp["registration_id"]]))
        require(hmac.compare_digest(invite, current), "partner_changed")
        managed = data.get("manual_setup")
        if enroll:
            require((managed or {}).get("stage", False) is stage, "wrong_connection_mode")
        if managed is not None:
            require(managed["partner"] == tp["registration_id"], "partner_changed")
        require(config["roles"][_HUB]["adapter"] == "claude-code", "wrong_adapter")
        name = "manual-" + invite + ".json"
        status = update("status", dest)
        if _entry(folder, name) is None:
            require(enroll, "start_required")
            require(status["status"] == "unregistered", "hub_already_enrolled")
            proof = dict(dest, key=secrets.token_hex(32), session_id=sid)
            request = dict(proof, expires_at=min(tp["expires_at"], int(time.time()) + 86400))
            plan = update("plan", request)
            result = update("register", dict(request, approval=plan["approval"]))
            actor = dict(proof, registration_id=result["registration_id"])
            parent = manual_session.claude_parent()
            if managed is not None:
                require(parent and manual_session.alive(parent), "hub_process_unverified")
                require("hub" not in managed, "hub_already_enrolled")
                managed["hub"] = actor["registration_id"]
            if parent:
                data["roles"][_HUB]["manual_parent"] = parent
            recheck()
            # A crash between these writes must not silently assign a new session.
            _create(folder, name, encode(actor))
            connect._save(folder, data)
        else:
            actor = json.loads(_read(folder, name, private=True))
            require(actor["project_id"] == project and actor["role"] == _HUB and
                    hmac.compare_digest(actor["session_id"], sid), "different_hub_session")
        update("resume", actor)
        hub = data["roles"][_HUB]
        if "manual_session" in hub or managed is not None:
            require(manual_session.matches(hub["manual_parent"], manual_session.claude_parent()),
                    "different_hub_process")
        recheck()
        return actor


def attach(root, actor, *, join=False):
    plan = mailbox.execute(root, "plan", actor)
    require(plan["scope"] == "local_text_only" and not plan["launch_authorized"], "wrong_scope")
    bound = dict(actor, pair_id=plan["pair_id"])
    if join:
        mailbox.execute(root, "join", bound)
    return bound


def _receipt(actor, rid):
    return "claim-" + digest(encode([actor["pair_id"], actor["role"], rid])) + ".json"


def _session_status(data, folder, project):
    hub = data["roles"][_HUB]
    link = hub.get("manual_session")
    if link and not manual_session.active(data):
        return dict(lifetime="hub_session", listener="inactive")
    if link and manual_session.alive(link.get("legacy_wait")):
        return dict(lifetime="hub_session", listener="legacy_wait")
    invite = digest(encode(["manual-v1", project, data["roles"][_TP]["id"]]))
    with manual_session.listener(folder, "manual-" + invite + ".json", probe=True) as busy:
        return dict(lifetime="hub_session" if link else "fixed",
                    listener="waiting" if busy else "idle")


def _listen(root, actor, invite):
    # The command stays attached to Claude Code. Empty polls never return
    # to the model. Release the registry before sleeping or waiting for work.
    with ExitStack() as guard:
        with connect._registry(root, write=False) as (data, config, stopped, folder, check):
            require(mailbox._pair(data, config, stopped, actor) == actor["pair_id"], "pair_changed")
            link = data["roles"][_HUB].get("manual_session", {})
            require(not manual_session.alive(link.get("legacy_wait")), "already_listening")
            guard.enter_context(manual_session.listener(folder, "manual-" + invite + ".json"))
            check()
        while True:
            report = exchange(root, actor, "wait", seconds=30)
            if report["pending"] or report["status"] != "timeout":
                return report


def exchange(root, actor, action, rid=None, *, text=None, seconds=30):
    """Never put session keys, proofs or a pending request body in a status response."""
    def call(op, **fields):
        return mailbox.execute(root, op, dict(actor, **fields))

    def summary(out):
        return {k: out[k] for k in ("status", "request_id", "duplicate", "pending",
                                    "direct_supported", "update_pending",
                                    "unconfirmed", "requests", "owner_approval") if k in out}

    if action == "wait":
        require(type(seconds) is int and 1 <= seconds <= 3600, "invalid_wait")
        until = time.monotonic() + seconds
        while True:
            remaining = until - time.monotonic()
            attempt = dict(actor, seconds=max(1, min(30, int(remaining))))
            result = mailbox.execute(root, "wait", attempt, idle_watch=actor["role"] == _HUB)
            if result["pending"] or result.get("update_pending") or time.monotonic() >= until:
                return summary(result)
    if action == "status":
        report = call(action)
        with connect._registry(root, write=False) as (data, config, stopped, folder, check):
            require(mailbox._pair(data, config, stopped, actor) == actor["pair_id"], "pair_changed")
            info = _session_status(data, folder, config["project_id"])
            check()
        return dict(summary(report), tp_approval=report.get("hub_profile") == manual_approval.profile(),
                    **info)
    require(identifier(rid), "invalid_request")
    if action in ("request", "reply"):
        return summary(call(action, request_id=rid, text=text))
    if action == "stop":
        return summary(call(action, request_id=rid))
    name = _receipt(actor, rid)
    if action == "take":
        delivery = call("take", request_id=rid)
        # One outstanding claim per side. A later stop can replace a claimed
        # request or reply. Preserve its earlier proof, never auto-ack a stop.
        kind = delivery["kind"]
        with connect._registry(root, write=True) as (_, _, _, folder, recheck):
            recheck()
            _create(folder, kind + "-" + name, encode({"receipt": delivery["receipt"]}))
        return dict(status="awaiting_ack", kind=kind, request_id=rid, text=delivery.get("text"))
    require(action in ("ack", "ack-stop"), "invalid_action")
    kind = "stop" if action == "ack-stop" else ("request" if actor["role"] == _HUB else "reply")
    with connect._registry(root, write=False) as (_, _, _, folder, recheck):
        require(_entry(folder, kind + "-" + name) is not None, "no_claim")
        receipt = json.loads(_read(folder, kind + "-" + name, private=True))["receipt"]
        recheck()
    if kind == "request":
        return summary(manual_approval.acknowledge(root, actor, rid, receipt))
    return summary(call("ack", request_id=rid, receipt=receipt))


def _reply_input(stream, *, legacy=False):
    limit = mailbox.REQUEST_LIMIT if legacy else mailbox.REPLY_LIMIT
    # Preserve CRLF and never substitute replacement characters for bad UTF-8.
    # Bound even an unterminated pipe. An oversize prefix is never deliverable.
    try:
        if stream is sys.stdin and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="surrogateescape", newline="")
        text = stream.read(limit + 2)
    except (OSError, ValueError, AttributeError):
        return None, dict(status="hold", reason="unreadable_input", storage="not_attempted",
                          send_authorized=False, launch_authorized=False)
    report = mailbox.text_report(text, reply=True, legacy=legacy, truncated=len(text) == limit + 2)
    valid = not report["reasons"]
    return text, dict(status="clear" if valid else "hold",
                      reason="text_valid" if valid else "invalid_text", storage="not_attempted",
                      send_authorized=False, launch_authorized=False, **report)


def check_reply(stream, *, legacy=False):
    """A local format check. No invitation, PID lookup, claims or journal access."""
    return _reply_input(stream, legacy=legacy)[1]


def participant(root, project, invite, session, args, stream):
    """Local command used only from the selected Claude Code working directory."""
    require(bool(args), "missing_action")
    cmd = args[0]
    if tuple(args) == ("check-reply",):
        return check_reply(stream)
    tp_approval = tuple(args) == ("start", "--tp-approval")
    direct = ((cmd == "change" and len(args) == 4)
              or (cmd == "worker" and len(args) in (4, 5))
              or (cmd in ("resume", "stopped", "wait-update") and len(args) == 3))
    stage_start = tuple(args) == ("start", "--stage")
    stage_action = cmd == "stage" and len(args) == 3
    require(stage_start or stage_action or tp_approval or direct or (len(args) == 1 and cmd in ("start", "wait", "status")) or
            (len(args) == 2 and cmd in ("take", "ack", "ack-stop", "reply", "stop")), "invalid_action")
    actor = _actor(root, project, invite, session, enroll=cmd == "start", stage=stage_start)
    bound = attach(root, actor, join=cmd == "start" and not tp_approval)
    if stage_action:
        from .stage import command
        return command(root, bound, args[1], args[2], stream)
    if direct:
        from .direct_commands import hub_update
        return hub_update(root, bound, args, stream)
    if cmd == "start":
        if tp_approval:
            manual_approval.join_with_tp_approval(root, bound)
        return dict(status="hub_ready", scope="stage" if stage_start else "local_text_only",
                    tp_approval=tp_approval,
                    launch_authorized=False)
    if cmd == "wait":
        return _listen(root, bound, invite)
    if cmd == "reply":
        body, report = _reply_input(stream)
        if report["status"] == "hold":
            return report
        result = exchange(root, bound, cmd, args[1], text=body)
        return dict(result, storage="already_saved" if result["duplicate"] else "saved")
    return exchange(root, bound, cmd, args[1] if len(args) == 2 else None)


def output(callback, *, replying=False):
    os.umask(0o077)
    try:
        result = callback()
        print(json.dumps(result, ensure_ascii=False), flush=True)
    except Exception as error:
        cause = "unverified"
        if isinstance(error, Hold) and error.args and re.fullmatch("[a-z_]{1,60}", str(error.args[0])):
            cause = error.args[0]
        report = dict(status="hold", reason=cause, launch_authorized=False)
        if replying:
            # A commit may have succeeded even if the caller lost its result.
            report.update(storage="unknown", send_authorized=False)
        print(json.dumps(report))
        return 2
    return 2 if result.get("status") == "hold" else 0


# The app gets a tiny launcher, never a copy of either service's login. Its
# digest pins the local Python build. Deployment only creates a new folder.
_LAUNCHER = '''#!/usr/bin/python3 -IBS
import hashlib
import os
from pathlib import Path
import stat
import sys

home = Path({folder!r})
build = Path({archive!r})
try:
    os.umask(0o077)
    if (home.resolve() != home or Path.cwd() != home or Path(__file__).resolve() != home / "relay"
        or not sys.flags.isolated or not sys.flags.no_site or not sys.flags.dont_write_bytecode):
        raise ValueError()
    for item, mode in [(home, 0o700), (home / ".claude", 0o700), (home / "relay", 0o700),
                       (home / ".claude/settings.json", 0o600), (home / "CLAUDE.md", 0o600), (build, 0o600)]:
        info = item.lstat()
        if (item.resolve() != item or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode
            or (not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
            raise ValueError()
    for item, expected in [(build, {pin!r}), (home / ".claude/settings.json", {settings!r}),
                           (home / "CLAUDE.md", {instructions!r})]:
        if hashlib.sha256(item.read_bytes()).hexdigest() != expected:
            raise ValueError()
    sys.path.insert(0, str(build))
    from thinkrelay import manual
    if not manual.__file__.startswith(str(build) + "/"):
        raise ValueError()
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    os.environ.clear()
    os.environ.update(PATH="/usr/bin:/bin", LANG="C.UTF-8", HOME="/nonexistent")
    sys.exit(manual.output(lambda: manual.participant(Path({root!r}), {project!r},
        {invite!r}, session, sys.argv[1:], sys.stdin), replying=sys.argv[1:2] == ["reply"]))
except Exception:
    print('{{"status":"hold","reason":"launcher_unverified"}}')
    sys.exit(2)
'''


def prepare(root, owner, folder, archive, pin, instructions, *, language=None, conversation=None):
    """Install an invitation in a fresh non-repository directory. No global settings."""
    invite = invitation(root, owner)
    return write_invitation(root, owner["project_id"], invite, folder, archive, pin, instructions,
                            language=language, conversation=conversation)


def check_location(root, folder):
    require(folder.is_absolute() and folder.resolve() == folder and folder.parent.is_dir()
            and folder.parent != folder, "unsafe_workspace")
    require(not folder.is_relative_to(root) and not root.is_relative_to(folder), "project_overlap")
    require(not any(os.path.lexists(p / n) for p in folder.parents for n in
                    ("CLAUDE.md", "CLAUDE.local.md", ".mcp.json", ".claude/CLAUDE.md")),
            "inherited_workspace")
    for parent in folder.parents:
        marker = parent / ".git"
        if os.path.lexists(marker):
            require(not marker.is_symlink() and marker.is_dir() and not any(marker.iterdir()),
                    "inherited_workspace")


def write_invitation(root, project, invite, folder, archive, pin, instructions, *,
                     language=None, conversation=None, stage=False):
    """Also used before committing a newly prepared registration under the project lock."""
    check_location(root, folder)
    require(not os.path.lexists(folder), "workspace_exists")
    require(archive.resolve() == archive and archive.is_file()
            and digest(archive.read_bytes()) == pin, "build_changed")
    from .startup import guide
    start = guide(explicit=language, conversation=conversation, stage=stage)
    settings = encode(_OPTIONS) + b"\n"
    command = _LAUNCHER.format(folder=str(folder), archive=str(archive), pin=pin,
                                root=str(root), project=project, invite=invite,
                                settings=digest(settings), instructions=digest(instructions))
    folder.mkdir(mode=0o700)
    (folder / ".claude").mkdir(mode=0o700)
    for name, data, mode in ((".claude/settings.json", settings, 0o600), ("CLAUDE.md", instructions, 0o600),
                             ("START.md", start, 0o600),
                             ("relay", command.encode(), 0o700)):
        with os.fdopen(os.open(folder / name, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, mode), "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    for path in (folder / ".claude", folder, folder.parent):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return dict(status="invited", launch_authorized=False)


def partner_binding(root, owner):
    require(owner["role"] == _TP, "wrong_role")
    invite = digest(encode(["manual-v1", owner["project_id"], owner["registration_id"]]))
    with connect._registry(root, write=False) as (data, config, stopped, folder, recheck):
        peer = json.loads(_read(folder, "manual-" + invite + ".json", private=True))
        require(peer["role"] == _HUB and peer["project_id"] == owner["project_id"], "wrong_peer")
        connect._validate("resume", peer)
        connect._update(data, config, stopped, "resume", peer, manual=True)
        recheck()
    bound = attach(root, owner)
    pair = digest(encode(["local-text-v1", data["binding"], {
        _TP: owner["registration_id"], _HUB: peer["registration_id"]}]))
    require(pair == bound["pair_id"], "pair_changed")
    return bound


def follow_session(root, owner):
    """TP opt-in for an already paired, live Code session. No renewal on restart."""
    bound = partner_binding(root, owner)
    require(mailbox.execute(root, "status", bound)["status"] == "paired", "pair_not_joined")
    with connect._registry(root, write=True) as (data, config, stopped, folder, check):
        require(mailbox._pair(data, config, stopped, owner) == bound["pair_id"], "pair_changed")
        hub = data["roles"][_HUB]
        parent = hub.get("manual_parent")
        require(manual_session.alive(parent) and parent["name"] == "claude", "hub_process_unverified")
        if "manual_session" not in hub:
            hub["manual_session"] = dict(partner=owner["registration_id"], hub=hub["id"],
                                         process=parent)
            check()
            require(manual_session.active(data), "hub_session_ended")
            connect._save(folder, data)
    return dict(status="paired", lifetime="hub_session", launch_authorized=False)


def partner(root, owner, args, stream):
    require(owner["role"] == _TP, "wrong_role")
    connect._validate("resume", owner)
    require(bool(args), "missing_action")
    cmd = args[0]
    require((len(args) == 1 and cmd in ("status", "accept", "wait", "follow-session")) or
            (len(args) == 2 and cmd in ("request", "take", "ack", "ack-stop", "stop")), "invalid_action")
    if cmd == "follow-session":
        return follow_session(root, owner)
    with connect._registry(root, write=False) as (data, config, stopped, folder, check):
        connect._update(data, config, stopped, "resume", owner, manual=True)
        if cmd == "status":
            hub = connect._update(data, config, stopped, "status",
                                  target(owner["project_id"], _HUB), manual=True)
            if hub["status"] != "registered":
                return dict(status="no_active_hub", launch_authorized=False)
        check()
    bound = partner_binding(root, owner)
    if cmd == "accept":
        return dict(status=mailbox.execute(root, "join", bound)["status"], launch_authorized=False)
    try:
        return exchange(root, bound, cmd, args[1] if len(args) == 2 else None,
                        text=stream.read(mailbox.REQUEST_LIMIT + 1) if cmd == "request" else None)
    except Hold as exc:
        if cmd == "status" and exc.args[0] == "pair_not_joined":
            return dict(status="awaiting_accept", launch_authorized=False)
        raise
