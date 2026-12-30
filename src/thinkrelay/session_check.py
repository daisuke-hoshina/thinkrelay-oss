"""Local diagnostics and a transaction-time gate for new, approved Hub requests."""

from . import connect, direct_sync, mailbox, manual, manual_approval, manual_session
from .project_config import valid_project_id
from .session_readiness import assess_session
from .validation import Hold, Refusal


_ADVICE = {
    "project_mismatch": "案件が一致しません。送信を止め、作業先と案件 ID を確認してください。",
    "project_stopped": "案件は停止中です。送信できません。",
    "retired_project": "既定版から外れた案件です。元の版で記録を確認し、新規の送信を止めてください。",
    "reconcile_first": "未解決の依頼があります。再送せず、元の依頼の受領・返信・停止状況を照合してください。",
    "start_hub": "未接続です。TP の準備後、専用フォルダで Hub の受信を開始してください。",
    "finish_pairing": "接続の途中です。TP と Hub が同じ接続に参加したか確認してください。",
    "reconnect": "有効な接続がありません。元の依頼を照合してから再接続してください。",
    "unverified": "接続を確認できません。案件設定と受信箱を確認してください。",
    "approval_not_enabled": "個別承認を照合できません。接続時の選択を確認してください。",
    "switching": "受信待機の切り替え中です。重複起動せず、切り替え後に再確認してください。",
    "check_listener": "待機がありません。Hub の作業中か、待機が中断したかを確認してください。",
    "ready_for_approval": "受信待機中です。新規依頼は送信範囲を示して本人の承認を得てください。",
}


def _report(*, project_match=True, stopped=False, connection="unknown", listener="unknown",
            outstanding=0, tp_approval=False):
    reason = assess_session(project_match=project_match, stopped=stopped, connection=connection,
                            listener=listener, outstanding=outstanding, tp_approval=tp_approval)
    return dict(schema_version=1, decision="clear" if reason == "ready_for_approval" else "hold",
                reason=reason, advice=_ADVICE[reason], connection=connection, listener=listener,
                outstanding=outstanding if connection in ("paired", "joining", "ended") else None,
                tp_approval=tp_approval, send_authorized=False, launch_authorized=False)


def _inspect(data, sessions, project, joined, jobs, *, ended=False):
    # A stop receipt is not evidence that the external work has stopped.
    unresolved = sum(job["state"] not in direct_sync.CLOSED for job in jobs.values())
    setup = data.get("manual_setup")
    if setup is not None:
        roles = data["roles"]
        if (setup["partner"] != roles["thinking_partner"]["id"] or
                setup.get("hub") != roles["hub"]["id"]):
            return _report()
        unresolved += sum(not ack for role in ("hub", "thinking_partner")
                          for ack in roles[role]["notices"].values())
    if ended:
        return _report(connection="ended", outstanding=unresolved)
    if (joined.keys() != {"hub", "thinking_partner"} or
            (setup is not None and "manual_session" not in data["roles"]["hub"])):
        return _report(connection="joining", outstanding=unresolved)
    listener = manual._session_status(data, sessions, project)["listener"]
    enabled = joined["hub"].get("tp_profile") == manual_approval.profile()
    stage = (setup or {}).get("stage") is True
    report = _report(connection="paired", listener=listener, outstanding=unresolved, tp_approval=enabled or stage)
    if stage:
        report.update(stage=True, tp_approval=False)
    return report


def require_ready(data, sessions, joined, jobs, *, project):
    """Called with the registry and mailbox locked, immediately before append."""
    report = _inspect(data, sessions, project, joined, jobs)
    if report["decision"] != "clear":
        raise Hold(report["reason"], "manual_approval")


def _check(root, expected, data, config, stopped, sessions):
    if expected != config["project_id"]:
        return _report(project_match=False)
    if stopped:
        return _report(stopped=True)
    hub = data["roles"].get("hub", {})
    if "manual_parent" in hub and "manual_session" not in hub:
        parent = hub["manual_parent"]
        if not manual_session.alive(parent) and not manual_session.ended(parent):
            raise Hold("hub_process_unverified", "manual")
    peers = {}
    ended = False
    for role in ("thinking_partner", "hub"):
        status = connect._update(data, config, stopped, "status",
                                 manual.target(expected, role), manual=True)
        if status["status"] == "unregistered":
            return _report(connection="missing")
        ended |= status["status"] == "inactive"
        peers[role] = status["registration_id"]
    pair = mailbox._pair_id(data, peers)
    with mailbox._bound_journal(root, data, sessions) as log:
        joined, jobs, _, _ = mailbox._snapshot(log, pair)
        return _inspect(data, sessions, expected, joined, jobs, ended=ended)


def check_session(root, project_id):
    """No credential input, message contents, registration ids or approvals in the output."""
    if not valid_project_id(project_id):
        raise Hold("invalid_project_id", "project_id")
    try:
        with connect._registry(root, write=False) as (data, config, stopped, sessions, recheck):
            report = _check(root, project_id, data, config, stopped, sessions)
            if report["decision"] == "clear":
                from .session_release import guard
                with guard(root, data, recovery=True) as retired:
                    if retired:
                        report.update(decision="hold", reason="retired_project",
                                      advice=_ADVICE["retired_project"])
            recheck()
            return report
    except Hold as exc:
        if exc.args[0] == "hub_process_unverified":
            return dict(_report(), reason=exc.args[0], advice=manual_session.PROCESS_ADVICE)
        return _report()
    except (Refusal, OSError, ValueError, KeyError, TypeError, AttributeError):
        return _report()
