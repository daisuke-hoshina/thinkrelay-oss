"""Prepare and inspect a manual local Hub. No model, message, or approval transport."""

import os
import secrets
import time

from . import connect, direct_sync, mailbox, manual, manual_approval, manual_session, session_folder, session_release
from .adapter import digest, encode
from .manual import require, target
from .project import _create, _entry, _read
from .project_config import valid_project_id
from .session_plan import plan_session
from .startup import prompt_details
from .validation import Hold, Refusal, identifier

_TP, _HUB = "thinking_partner", "hub"


def _identity():
    # Local context guard, not a vendor credential or signed proof of identity.
    thread = os.getenv("CODEX_THREAD_ID")
    session = os.getenv("CODEX_SESSION_ID")
    require(not (thread and session and thread != session), "owner_mismatch")
    require(identifier(thread or session), "tp_session_required")
    return thread or session


def _invite(project, registration):
    return digest(encode(["manual-v1", project, registration]))


def _owner(project, session, sessions, entry):
    require(entry["session"] == digest(session.encode()), "owner_mismatch")
    invite = _invite(project, entry["id"])
    key = _read(sessions, "partner-" + invite, private=True).decode("ascii")
    require(entry["key"] == digest(key.encode()), "owner_mismatch")
    proof = dict(target(project, _TP), session_id=session, key=key, registration_id=entry["id"])
    connect._validate("resume", proof)
    return proof


def _report(reason, *, clear=False, **details):
    return dict(schema_version=1, decision="clear" if clear else "hold", reason=reason,
                launch_authorized=False, send_authorized=False, **details)


def _inspect(root, data, config, sessions, session):
    project = config["project_id"]
    roles = data["roles"]
    setup = data.get("manual_setup")
    if setup is None:
        # Never adopt a Connect-only registration or an earlier hand-built pair.
        require(_TP not in roles and _HUB not in roles and "mailbox" not in data,
                "existing_registration")
        return dict(state="missing", outstanding=0), None
    require(roles.get(_TP, {}).get("id") == setup["partner"] and
            roles.get(_HUB, {}).get("id") == setup.get("hub"), "registration_changed")
    tp = roles[_TP]
    owner = _owner(project, session, sessions, tp)
    invite = _invite(project, tp["id"])
    folder = session_folder.verify(root, project, invite, setup["stamp"])
    info = dict(state="prepared", hub_folder=str(folder), outstanding=0,
                listener="idle", lifetime="fixed", tp_approval=False)
    expired = False
    for role in (_TP, _HUB):
        if role in roles:
            require(roles[role]["policy"] == digest(encode(config)), "registration_plan_changed")
            status = connect._update(data, config, False, "status", target(project, role), manual=True)
            expired |= status["status"] == "inactive"
            info["outstanding"] += status["pending"]
    with mailbox._bound_journal(root, data, sessions) as journal:
        if _HUB not in roles:
            require(_entry(sessions, "manual-" + invite + ".json") is None, "incomplete_enrollment")
            if expired:
                info["state"] = "ended"
            return info, owner
        pair = mailbox._pair_id(data, {_TP: tp["id"], _HUB: roles[_HUB]["id"]})
        joined, jobs, _, _ = mailbox._snapshot(journal, pair)
        info["outstanding"] += sum(job["state"] not in direct_sync.CLOSED for job in jobs.values())
        info["direct_supported"] = direct_sync.supported(joined)
        if setup.get("stage"):
            info["stage_holds"] = {rid: j["stage_hold"] for rid, j in jobs.items()
                                   if "stage_hold" in j and j["state"] not in direct_sync.CLOSED}
    hub = roles[_HUB]
    parent = hub.get("manual_parent")
    alive = manual_session.alive(parent)
    if not alive:
        require(manual_session.ended(parent), "hub_process_unverified")
    info.update(manual._session_status(data, sessions, project))
    info["tp_approval"] = joined.get(_HUB, {}).get("tp_profile") == manual_approval.profile()
    if not alive or expired:
        require(not alive or "manual_session" not in hub, "hub_process_unverified")
        with manual_session.listener(sessions, "manual-" + invite + ".json", probe=True) as busy:
            require(not busy, "listener_still_active")
        info.update(state="ended", listener="inactive")
    elif _HUB in joined and _TP in joined and "manual_session" in hub:
        info["state"] = "connected"
    else:
        info["joining"] = _HUB in joined
    return info, owner


def _publish(root, data, config, sessions, check, session, prompt, tp_approval, stage):
    """Only publish the new pair's invitation after the complete folder is durable.

    The exclusive registry lock spans the journal inspection and this replacement.
    Failure before publication leaves an inert folder, never a reusable old invite.
    """
    project = config["project_id"]
    deployment = session_release.deployment(root)
    for role in (_HUB, _TP):
        if role in data["roles"]:
            old = dict(target(project, role), registration_id=data["roles"][role]["id"])
            connect._update(data, config, False, "revoke", old)
    key = secrets.token_hex(32)
    request = dict(target(project, _TP), session_id=session, key=key, expires_at=int(time.time()) + 86400)
    plan = connect._update(data, config, False, "plan", request)
    record = connect._update(data, config, False, "register", dict(request, approval=plan["approval"]))
    registration = record["registration_id"]
    invite = _invite(project, registration)
    folder, stamp = session_folder.create(root, sessions, project, invite, prompt["language"], stage=stage)
    _create(sessions, "partner-" + invite, key.encode())
    data["manual_setup"] = dict(partner=registration, stamp=stamp, language=prompt["language"],
                                tp_approval=tp_approval)
    if stage:
        data["manual_setup"].update(stage=True, stage_version=2, experiment_version=1, long_job_version=1,
                                    codex_review_version=1)
    if deployment is not None:
        data["manual_setup"]["deployment"] = deployment
    check()
    # Finish SQLite initialization first. If publishing the registry fails, a
    # subsequent prepare can verify the existing empty journal without resetting it.
    with mailbox._bound_journal(root, data, sessions, create="mailbox" not in data, defer_save=True):
        check()
    connect._save(sessions, data)
    return dict(state="prepared", outstanding=0, hub_folder=str(folder))


def _step(root, action, project_id, lang, conversation_lang, tp_approval, stage=False):
    with connect._registry(root, write=action in ("prepare", "reconnect"),
                           new_connection=action != "status") as context:
        data, config, stopped, sessions, check = context
        project = config["project_id"]
        require(project_id is None or valid_project_id(project_id), "invalid_project_id")
        require(project_id is None or project == project_id, "project_mismatch")
        require(not stopped, "project_stopped")
        require(config["roles"][_TP]["adapter"] == "codex" and
                config["roles"][_HUB]["adapter"] == "claude-code", "wrong_adapter")
        session = _identity()
        info, owner = _inspect(root, data, config, sessions, session)
        check()
        op = "reconnect" if action == "reconnect" else "prepare"
        reason = plan_session(operation=op, project_match=True, stopped=False, owner_match=True,
                              verified=True, state=info["state"], outstanding=info["outstanding"])
        if data.get("manual_setup", {}).get("stage"):
            info["stage"] = True
        if reason == "reconcile_first":
            return _report(reason, **info), owner
        if action == "accept":
            if info.get("joining"):
                return None, owner
            if info["state"] != "connected":
                return _report("hub_not_ready", **info), None
        if reason in ("create", "replace_expired") and action in ("prepare", "reconnect"):
            prompt = prompt_details(explicit=lang, conversation=conversation_lang, tp_approval=tp_approval)
            info = _publish(root, data, config, sessions, check, session, prompt, tp_approval, stage)
        if stage or tp_approval:
            require(data.get("manual_setup", {}).get("stage", False) == stage, "new_connection_required")
        if data.get("manual_setup", {}).get("stage"):
            info["stage"] = True
        if "joining" in info:
            return _report("accept_required" if info["joining"] else "finish_hub_start", **info), None
        if info["state"] == "prepared":
            setup = data["manual_setup"]
            info["hub_prompt"] = prompt_details(explicit=setup["language"], tp_approval=setup["tp_approval"],
                                                stage=setup.get("stage", False))
            return _report(reason, clear=True, next_step="open_hub", **info), None
        if info["state"] == "connected":
            return _report(reason, clear=True, next_step="check", **info), owner
        if action == "status" and info["state"] == "missing":
            reason = "prepare_required"
        return _report(reason, **info), None


def manage(root, action, project_id=None, *, lang=None, conversation_lang=None, tp_approval=False, stage=False):
    try:
        require(type(stage) is bool and not (tp_approval and stage), "invalid_mode")
        require(action in ("prepare", "status", "accept", "reconnect"), "invalid_action")
        report, owner = _step(root, action, project_id, lang, conversation_lang, tp_approval, stage)
        if report is not None:
            return report
        # Only the originating TP can join. A crash between these idempotent steps
        # leaves the same invitation and is recovered with the same command.
        require(manual.partner(root, owner, ["accept"], None)["status"] == "paired", "pair_not_joined")
        manual.follow_session(root, owner)
        return manage(root, "status", project_id)
    except Hold as exc:
        if exc.args[0] == "hub_process_unverified":
            return _report(exc.args[0], advice=manual_session.PROCESS_ADVICE)
        return _report(exc.args[0])
    except (Refusal, OSError, ValueError, TypeError, KeyError, AttributeError):
        return _report("unverified")


def partner(root, project_id):
    """Internal TP integration for manual_approval.submit and manual.exchange, never CLI output."""
    report, owner = _step(root, "status", project_id, None, None, False)
    require(report.get("state") == "connected" and owner is not None, "pair_not_joined")
    return manual.partner_binding(root, owner)
