"""Local manual controls. No chat scraping, model launch, or delegated authority."""

import time

from . import direct_sync, mailbox, manual
from .manual import require
from .validation import fields, identifier

TP_ACTIONS = ("updates", "read-update", "ack-update", "receive-stop", "confirm-worker", "confirm-stop")


def _safe(report):
    return dict(report, launch_authorized=False, send_authorized=False,
                resume_authorized=False, delegate_once=False)


def _wait_update(root, actor, rid, notice):
    """Listen locally for the TP receipt, a conflict, or a stop, without taking a job."""
    require(identifier(rid) and identifier(notice), "invalid_notice")
    while True:
        before = mailbox._changes(root)
        report = mailbox.execute(root, "status", actor)
        job = report["requests"].get(rid)
        require(job and notice in job.get("updates", {}), "unknown_notice")
        item = job["updates"][notice]
        if (item["acknowledged"] or job.get("update_conflict") or item["disposition"] != "notify_change" or
                job["state"] != "received" or any(other["disposition"] != "notify_change"
                                                 for other in job["updates"].values())):
            return _safe(dict(status=job["state"], update_hold=job["update_hold"], **item))
        # Revalidate even when file timestamps do not change. Never hold a
        # registry or journal lock while sleeping.
        for _ in range(30):
            time.sleep(0.5)
            if before is None or mailbox._changes(root) != before:
                break


def hub_update(root, actor, args, stream):
    require(actor["role"] == "hub", "wrong_role")
    cmd, rid, value = args[:3]
    if cmd == "worker":
        request = dict(actor, request_id=rid, slot=value, observation=args[3],
                       task_id=args[4] if len(args) == 5 else None)
        return _safe(mailbox.execute(root, cmd, request))
    if cmd == "wait-update":
        return _wait_update(root, actor, rid, value)
    if cmd == "stopped":
        return _safe(mailbox.execute(root, cmd, dict(actor, request_id=rid, workers=value)))
    require(cmd in ("change", "resume"), "invalid_action")
    # Only the explicitly supplied one-line summary enters this pair's journal.
    text = stream.read(514).removesuffix("\n")
    request = dict(actor, request_id=rid, instruction=cmd, notice_id=value,
                   scope=args[3] if cmd == "change" else "unknown", summary=text)
    return _safe(mailbox.execute(root, "direct", request))


def tp_update(root, actor, action, *, request_id=None, notice_id=None, wait=None, workers=None,
              acknowledgement=None):
    """The caller has authenticated the originating TP. No raw actor data in replies."""
    require(action in TP_ACTIONS and actor["role"] == "thinking_partner", "wrong_role")
    if action == "updates":
        if wait is not None:
            require(type(wait) is int and 1 <= wait <= 30, "invalid_wait")
            status = manual.exchange(root, actor, "wait", seconds=wait)
        else:
            status = mailbox.execute(root, "status", actor)
        selected = {rid: job for rid, job in status["requests"].items()
                    if job.get("updates") or job["state"] in direct_sync.STOPPING
                    or job["state"] == "stop_confirmed"}
        return _safe(dict(status=status["status"], direct_supported=status["direct_supported"],
                          pending=status["pending"], update_pending=status["update_pending"],
                          requests=selected))
    req = dict(actor, request_id=request_id)
    if action in ("read-update", "ack-update"):
        req["notice_id"] = notice_id
    if action == "ack-update":
        fields(acknowledgement, "acknowledgement", "receipt", "resolution")
        req.update(acknowledgement)
    if action == "confirm-worker":
        fields(acknowledgement, "acknowledgement", "slot", "task_id")
        req.update(acknowledgement, observation="confirm_ended")
        return _safe(mailbox.execute(root, "worker", req))
    if action == "confirm-stop":
        req["workers"] = workers
    return _safe(mailbox.execute(root, action, req))
