"""割当の時間監視と、Hub が確認した成果・未解決事項の集約。"""

import json
from datetime import datetime, timedelta

from .messages import timestamp, validate
from .validation import Hold


ACK_WAIT = timedelta(seconds=60)
ESCALATION_WAIT = timedelta(minutes=10)


def _utc(value):
    return value.isoformat().replace("+00:00", "Z")


def _incident(row, now):
    """経過時間だけでは失敗や再送を決めない。実行確認後は個別期限を待つ。"""
    state = row["state"]
    if state == "unknown":
        return "execution_unknown", now
    if state == "reported" and not row["artifact_ref"]:
        return "missing_artifact", now
    if state == "running":
        deadline = timestamp(json.loads(row["body"])["payload"]["deadline"])
        if now >= deadline or row["investigation"] == "deadline_exceeded":
            return "deadline_exceeded", deadline
    if (state in ("assigned", "starting", "held") and not row["receipt_at"]
            and not row["withdrawn"]):
        due = timestamp(row["first_sent_at"]) + ACK_WAIT
        if now >= due or row["investigation"] == "ack_timeout":
            return "ack_timeout", due
    return None, None


def monitor(db, now, request_id=None, dispatch_id=None):
    """再開直後にも判定する。停止中の期限超過は本来の開始時刻から計算する。"""
    rows = db.execute("""SELECT d.*, t.state, t.artifact_ref, r.withdrawn
                         FROM dispatches d JOIN tasks t ON t.dispatch_id=d.id
                         JOIN requests r ON r.id=t.request_id
                         WHERE (? IS NULL OR t.request_id=?) AND (? IS NULL OR d.id=?)
                         AND (d.investigation IS NOT NULL OR t.state NOT IN ('verified','failed','cancelled'))""",
                      (request_id, request_id, dispatch_id, dispatch_id))
    for row in rows.fetchall():
        reason, start = _incident(row, now)
        if not reason:
            if row["investigation"]:
                db.execute("UPDATE dispatches SET investigation=NULL WHERE id=?", (row["id"],))
            continue
        # 同じ未解決事象が継続する間は、通知や担当変更で期限を延ばさない。
        escalated = None
        if row["investigation"]:
            start = datetime.fromisoformat(row["reconcile_started_at"])
            escalated = row["escalated_at"]
        if not escalated and now >= start + ESCALATION_WAIT:
            escalated = _utc(start + ESCALATION_WAIT)
        if reason != row["investigation"] or escalated != row["escalated_at"]:
            db.execute("""UPDATE dispatches SET investigation=?,reconcile_started_at=?,escalated_at=?
                          WHERE id=?""", (reason, _utc(start), escalated, row["id"]))


def _exception(reason, evidence, task=None, decision="hub"):
    if reason in ("cost_unverified", "not_granted", "outside_grant", "protected_area"):
        decision = "user"
    elif task and (task["escalated"] or (task["state"] == "failed" and task["attempt"] >= 3)):
        decision = "thinking_partner"
    return dict(task_id=task["task_id"] if task else None, dispatch_id=task["dispatch_id"] if task else None,
                reason=reason, evidence_ref=evidence, decision_to=decision)


def _detail(db, task, verified, review):
    task.update(first_sent_at=None, ack_at=None, reconcile_started_at=None, investigating=False,
                escalated=False, blocked_by=[], collected=bool(task["artifact_ref"]))
    if not task["dispatch_id"]:
        if task["state"] != "created":
            raise Hold("incomplete_ledger", "ledger.dispatches")
        return []
    row = db.execute("SELECT * FROM dispatches WHERE id=? AND request_id=?",
                     (task["dispatch_id"], task["request_id"])).fetchone()
    if not row:
        raise Hold("incomplete_ledger", "ledger.dispatches")
    dispatch = json.loads(row["body"])
    validate(dispatch)
    if dispatch["kind"] != "dispatch" or any(dispatch[k] != task[k] for k in (
            "task_id", "request_id", "dispatch_id", "attempt", "owner_generation")):
        raise Hold("inconsistent_dispatch", "ledger.dispatches")
    blocked = [dep for dep in dispatch["payload"]["depends_on"] if dep not in verified]
    task.update(first_sent_at=row["first_sent_at"], ack_at=row["ack_at"],
                reconcile_started_at=row["reconcile_started_at"], investigating=bool(row["investigation"]),
                escalated=bool(row["investigation"] and row["escalated_at"]), blocked_by=blocked,
                owner=dispatch["recipient"], deadline=dispatch["payload"]["deadline"])
    issues = []
    if not review and task["review_ref"]:
        legacy = db.execute("SELECT body FROM messages WHERE id=?", (task["review_ref"],)).fetchone()
        if not legacy:
            raise Hold("incomplete_ledger", "ledger.messages")
        message = json.loads(legacy[0])
        validate(message)
        if message["kind"] != "review" or message["dispatch_id"] != task["dispatch_id"]:
            raise Hold("review_mismatch", "task.review_ref")
        task.update(review_verdict=message["payload"]["verdict"],
                    review_evidence_ref=message["payload"]["evidence_ref"])
        if task["review_verdict"] == "reject":
            issues.append(_exception("review_reject", task["review_evidence_ref"], task))
    reason = task["hold_reason"]
    if task["state"] == "failed":
        reason = "execution_failed"
    if task["state"] == "cancelled":
        reason = reason or "cancelled"
    if reason == "dependencies_pending" and not blocked:
        reason = None
    if blocked:
        issues.append(_exception("dependencies_pending", dispatch["message_id"], task))
    evidence = task["evidence_ref"] or row["progress_ref"] or task["launch_id"] or dispatch["message_id"]
    if reason and reason != "dependencies_pending":
        issues.append(_exception(reason, evidence, task))
    if row["investigation"]:
        issues.append(_exception(row["investigation"], evidence, task))
    return issues


def summarize(db, status, request, review):
    """同じトランザクション内の状態から進捗と最終報告を組み立てる。"""
    tasks = status["tasks"]
    verified = {t["task_id"] for t in tasks if t["state"] == "verified"}
    issues = [issue for task in tasks for issue in _detail(db, task, verified, review)]
    if status["withdrawn"] or status["hold_reason"]:
        reason = "withdrawn" if status["withdrawn"] else status["hold_reason"]
        issues.append(_exception(reason, request["message_id"], decision="thinking_partner"))
    # 固定の成功が以前の拒否を解消する。最終報告や別操作の拒否とは混同しない。
    blocked = db.execute("""SELECT action,reason,evidence_ref FROM events WHERE request_id=?
                            AND action IN ('review_blocked','review_pinned','review')
                            ORDER BY rowid DESC LIMIT 1""", (status["request_id"],)).fetchone()
    if (blocked and blocked["action"] == "review_blocked" and not status["complete"]
            and not status["withdrawn"] and not status["hold_reason"]):
        issues.append(_exception(blocked["reason"], blocked["evidence_ref"], decision="user"))
    elif review and review["state"] != "pass":
        issues.append(_exception("review_" + review["state"], review["evidence_ref"] or review["review_id"]))
    elif not review and request["payload"]["review_required"] and all(
            t["collected"] for t in tasks) and any(not t["review_ref"] for t in tasks):
        issues.append(_exception("review_required", request["message_id"]))
    uncollected = [task["task_id"] for task in tasks if not task["collected"]]
    if status["complete"] and (issues or uncollected):
        raise Hold("incomplete_ledger", "ledger.tasks")
    return dict(status, uncollected=uncollected, exceptions=issues)
