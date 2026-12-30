"""本人の判断で許可された実行の予約・消費・回収。担当への委任とは別の経路。"""

from contextlib import contextmanager
import json
from pathlib import Path
from uuid import uuid4

from . import governance_rules as rules
from .messages import authorize, encode, timestamp, validate
from .storage import _review_change, active, one
from .validation import Deny, Hold, Refusal, identifier


def _id(value, field):
    if not identifier(value):
        raise Hold("invalid_id", field)
    return value


def _decision(db, key):
    row = one(db, "SELECT * FROM decisions WHERE id=?", _id(key, "decision_id"))
    return row, rules.decision(json.loads(row["body"]))


def _run(db, key):
    row = one(db, "SELECT * FROM runs WHERE run_id=?", _id(key, "run_id"))
    return _decode(row)


def _decode(row):
    return dict(row, job=json.loads(row["job"]), receipt=json.loads(row["receipt"] or "{}"))


def _public(run):
    return {k: v for k, v in run.items() if k != "logical_key"}


def _grant(project, member, operation, location):
    if (project["members"][member]["grants"].get(operation) != location
            or Path(project["root"]) / location != Path(project[location])):
        raise Deny("not_granted", "registry.grants." + operation)


def _authority(project, actor, partner):
    # 同一世代で一時的に権限だけを外した登録も検出。関係のない設定は含めない。
    def identity(name, *operations):
        member = project["members"].get(name)
        if not member:
            return None
        return (member["role"], member["session"], member["generation"], member["product"],
                *(member["grants"].get(k) for k in operations))

    return (project["store"], project["inbox"], identity(actor, "update", "execute"),
            identity(partner, "request", "approve"))


def _totals(db, approval):
    rows = db.execute("SELECT * FROM runs WHERE decision_id=? ORDER BY rowid",
                      (approval["decision_id"],))
    runs = [_decode(row) for row in rows]
    reserved = [r for r in runs if r["state"] == "reserved"]
    used = [r for r in runs if r["state"] in ("unknown", "verified", "failed")]
    alert = db.execute("""SELECT run_id,reason,cost_observation FROM governance_events
                          WHERE decision_id=? AND cost_observation IS NOT NULL
                          ORDER BY rowid LIMIT 1""", (approval["decision_id"],)).fetchone()
    return dict(reserved=len(reserved), used=len(used),
                reserved_cost=sum(r["job"]["cost"] for r in reserved),
                spent=sum(r["job"]["cost"] for r in used),
                unknown=any(r["state"] == "unknown" for r in runs),
                cost_hold=(dict(run_id=alert["run_id"], reason=alert["reason"],
                                observation=json.loads(alert["cost_observation"])) if alert else None),
                runs=[_public(r) for r in runs])


class Governance:
    def __init__(self, ledger):
        self.ledger = ledger

    @contextmanager
    def _operation(self, action, *, decision_id=None, run_id=None, request_id=None):
        """通常の拒否でも時刻・照合済み証拠・拒否理由を確定してから応答する。"""
        failure = None
        with self.ledger._transaction() as db:
            now = self.ledger._time()
            db.execute("""INSERT INTO governance_clock VALUES (1, ?) ON CONFLICT(id)
                          DO UPDATE SET observed=max(observed, excluded.observed)""", (now,))
            if identifier(run_id):
                row = db.execute("SELECT decision_id FROM runs WHERE run_id=?", (run_id,)).fetchone()
                if row:
                    decision_id = row[0]
            if identifier(decision_id):
                row = db.execute("SELECT request_id FROM decisions WHERE id=?", (decision_id,)).fetchone()
                if row:
                    request_id = row[0]
            trace = dict(outcome="accepted", reason=None, evidence=None, run_id=run_id)
            try:
                yield db, trace
            except Refusal as error:
                # 業務上の変更は各検査を通過した後だけ行う。DB エラーは全体をロールバック。
                trace.update(outcome=error.decision, reason=error.args[0])
                failure = error
            if action != "status" or failure:
                did, run, rid = (v if identifier(v) else None
                                 for v in (decision_id, trace["run_id"], request_id))
                db.execute("INSERT INTO governance_events VALUES (?,?,?,?,?,?,?,?,?)",
                           (now, action, did, run, rid, trace["outcome"], trace["reason"],
                            trace["evidence"], trace.get("cost_observation")))
                self.ledger._event(db, "governance_" + action, rid, evidence=run or did,
                                   reason=trace["reason"])
        if failure:
            raise failure

    def _partner(self, db, source, approval):
        ledger = self.ledger
        project = ledger.project
        rid = approval["request_id"]
        record = one(db, "SELECT * FROM requests WHERE id=?", rid)
        request = json.loads(record["body"])
        validate(request)
        if (approval["project_id"] != ledger.project_id or request["project_id"] != ledger.project_id
                or request["kind"] != "request" or request["request_id"] != rid
                or approval["task_id"] not in request["payload"]["task_ids"]):
            raise Deny("request_mismatch", "decision")
        one(db, "SELECT 1 FROM tasks WHERE request_id=? AND task_id=?", rid, approval["task_id"])
        authorize(ledger.registry, source, ledger.project_id, "thinking_partner", "request",
                  project["inbox"], project["task"]["generation"])
        if source["member_id"] != request["sender"] or encode(source) != record["partner"]:
            raise Deny("sender_mismatch", "source")
        _grant(project, source["member_id"], "approve", "inbox")
        return request["payload"]

    def _time_reason(self, db, approval, payload):
        now = self.ledger._time()
        db.execute("UPDATE governance_clock SET observed=max(observed, ?)", (now,))
        last = one(db, "SELECT observed FROM governance_clock WHERE id=1")[0]
        if timestamp(last) >= min(timestamp(payload["deadline"]), timestamp(approval["expires_at"])):
            return "expired"
        if now < last:
            return "clock_reversed"
        return None

    def _stop(self):
        try:
            (self.ledger.path.parent / "STOP").lstat()
        except FileNotFoundError:
            return
        except OSError:
            raise Hold("stop_unavailable", "store.STOP") from None
        raise Hold("emergency_stop", "store.STOP")

    def _legacy_reviews(self, db, request, tasks):
        """固定版のない依頼は、各判定の原便と受領以降の登録履歴を照合する。"""
        for task in tasks:
            row = one(db, """SELECT body,epoch FROM messages WHERE id=? AND id=original_id""",
                      task["review_ref"])
            message = json.loads(row["body"])
            validate(message)
            parent = one(db, "SELECT original_id FROM messages WHERE id=?", message["reply_to"])[0]
            snapshot = message["payload"]
            if (message["kind"] != "review" or message["project_id"] != self.ledger.project_id
                    or parent != task["result_id"] or snapshot["verdict"] != "pass"
                    or snapshot["target_sha"] != task["target_sha"]
                    or any(message[k] != task[k] for k in
                           ("request_id", "task_id", "dispatch_id", "attempt", "owner_generation"))):
                raise Hold("review_mismatch", "task.review_ref")
            epoch = row["epoch"]
            origin = json.loads(one(db, "SELECT registration FROM registry_versions WHERE epoch=?", epoch)[0])
            name = message["sender"]
            member = origin["members"][name]
            reviewer = dict(schema_version=1, project_id=self.ledger.project_id, member_id=name,
                            session=member["session"], generation=member["generation"])
            self.ledger._review_authority(db, request, reviewer, snapshot)
            for version, in db.execute("SELECT registration FROM registry_versions WHERE epoch>?", (epoch,)):
                if reason := _review_change(origin, json.loads(version), reviewer):
                    raise Hold(reason, "task.review_ref")

    def _gate(self, db, row, approval, extra_cost=None):
        ledger = self.ledger
        actor = approval["actor"]
        if row["revoked_by"]:
            raise Deny("revoked", "decision_id")
        if actor != ledger.hub["member_id"] or row["actor"] != encode(ledger.hub):
            raise Deny("stale_actor", "decision.actor")
        _grant(ledger.project, actor, "execute", "store")
        source = json.loads(row["partner"])
        payload = self._partner(db, source, approval)
        rid = approval["request_id"]
        request = active(db, rid)
        status = ledger._status(db, rid)
        reviewed = payload["review_required"] or "review_id" in status
        if reviewed and not status["complete"]:
            raise Hold("verification_pending", "request")
        if reviewed and "review_id" not in status:
            self._legacy_reviews(db, request, status["tasks"])
        current = _authority(ledger.project, actor, source["member_id"])
        for (version,) in db.execute("SELECT registration FROM registry_versions WHERE epoch>=?",
                                     (row["epoch"],)):
            project = json.loads(version)
            if _authority(project, actor, source["member_id"]) != current:
                raise Deny("authority_changed", "decision.actor")
            if reviewed and any(project["task"][k] != ledger.project["task"][k]
                                for k in ("base_sha", "target_sha")):
                raise Hold("revision_mismatch", "decision")
        totals = _totals(db, approval)
        if totals["cost_hold"]:
            raise Hold(totals["cost_hold"]["reason"], "decision_id")
        if totals["unknown"]:
            raise Hold("execution_unknown", "decision_id")
        if totals["used"] + totals["reserved"] + int(extra_cost is not None) > approval["limit"]:
            raise Hold("limit_exceeded", "decision.limit")
        if totals["spent"] + totals["reserved_cost"] + (extra_cost or 0) > approval["budget"]:
            raise Hold("budget_exceeded", "decision.budget")
        if reason := self._time_reason(db, approval, payload):
            raise Hold(reason, "decision.expires_at")
        self._stop()

    def record(self, source, decision):
        body = decision if isinstance(decision, dict) else {}
        with self._operation("record", decision_id=body.get("decision_id"),
                             request_id=body.get("request_id")) as (db, trace):
            data = rules.decision(decision)
            payload = self._partner(db, source, data)
            key, ref = data["decision_id"], data["source_ref"]
            trace["evidence"] = ref
            if data["actor"] != self.ledger.hub["member_id"]:
                raise Deny("wrong_actor", "decision.actor")
            previous = db.execute("SELECT * FROM decisions WHERE id=? OR source_ref=?", (key, ref)).fetchone()
            if previous:
                if (previous["body"] != encode(data) or previous["partner"] != encode(source)
                        or previous["actor"] != encode(self.ledger.hub)):
                    raise Deny("decision_conflict", "decision_id", "source_ref")
                trace["outcome"] = "duplicate"
                return dict(decision_id=key, duplicate=True, revoked=bool(previous["revoked_by"]))
            active(db, data["request_id"])
            if reason := self._time_reason(db, data, payload):
                raise Hold(reason, "decision.expires_at")
            db.execute("""INSERT INTO decisions(id,source_ref,request_id,body,partner,actor,epoch)
                          VALUES (?,?,?,?,?,?,?)""",
                       (key, ref, data["request_id"], encode(data), encode(source),
                        encode(self.ledger.hub), self.ledger._epoch))
            return dict(decision_id=key, duplicate=False, revoked=False)

    def revoke(self, source, decision_id, evidence_ref):
        with self._operation("revoke", decision_id=decision_id) as (db, trace):
            row, approval = _decision(db, decision_id)
            self._partner(db, source, approval)
            trace["evidence"] = _id(evidence_ref, "evidence_ref")
            duplicate = bool(row["revoked_by"])
            if not duplicate:
                db.execute("UPDATE decisions SET revoked_by=? WHERE id=?", (evidence_ref, decision_id))
                db.execute("""UPDATE runs SET state='cancelled', reason='revoked'
                              WHERE decision_id=? AND state='reserved'""", (decision_id,))
            return dict(decision_id=decision_id, revoked=True, duplicate=duplicate)

    def reserve(self, decision_id, job):
        with self._operation("reserve", decision_id=decision_id) as (db, trace):
            row, approval = _decision(db, decision_id)
            job = job.copy() if type(job) is dict else job
            key = rules.conditions(approval, job)
            if db.execute("SELECT 1 FROM runs WHERE logical_key=?", (key,)).fetchone():
                raise Deny("duplicate_execution", "job")
            run_id = uuid4().hex
            self._gate(db, row, approval, job["cost"])
            db.execute("""INSERT INTO runs(run_id,decision_id,logical_key,job,state)
                          VALUES (?,?,?,?,'reserved')""", (run_id, decision_id, key, encode(job)))
            trace.update(run_id=run_id, outcome="reserved")
            return dict(run_id=run_id, decision_id=decision_id, state="reserved")

    def execute(self, run_id, launch):
        with self._operation("execute", run_id=run_id) as (db, trace):
            run = _run(db, run_id)
            if run["state"] == "cancelled":
                raise Deny("revoked", "decision_id")
            if run["state"] != "reserved":
                raise Deny("already_claimed", "run_id")
            if not callable(launch):
                raise Hold("invalid_launcher", "launch")
            row, approval = _decision(db, run["decision_id"])
            if rules.conditions(approval, run["job"]) != run["logical_key"]:
                raise Hold("job_mismatch", "run_id")
            self._gate(db, row, approval)
            db.execute("UPDATE runs SET state='unknown',reason='launch_unconfirmed' WHERE run_id=?", (run_id,))
            trace["outcome"] = "unknown"

        # 確定後に停止しても消費済みのまま。外部応答待ちの間に撤回や照合ができる。
        try:
            receipt = launch(run_id, run["job"])
        except Exception:
            receipt = None
        return self._accept(run_id, receipt, initial=True)

    def reconcile(self, run_id, receipt):
        return self._accept(run_id, receipt, initial=False)

    def _accept(self, run_id, receipt, *, initial):
        action = "observe" if initial else "reconcile"
        with self._operation(action, run_id=run_id) as (db, trace):
            run = _run(db, run_id)
            if run["state"] in ("verified", "failed"):
                # 原結果と予約時の消費額は固定し、遅着した矛盾を判断単位で永続保留する。
                conflict = rules.late_cost_conflict(run_id, run["job"]["cost"], run["receipt"], receipt)
                if conflict:
                    reason, observation = conflict
                    trace.update(cost_observation=encode(observation), evidence=observation.get("evidence_ref"))
                    raise Hold(reason, "receipt.cost")
                _, state, _ = rules.observe(run_id, run["job"]["cost"], run["receipt"], receipt)
                if state == run["state"]:
                    trace["outcome"] = "duplicate"
                    return _public(run)
                raise Deny("receipt_conflict", "receipt")
            if run["state"] != "unknown":
                raise Deny("not_started", "run_id")
            if run["reason"] in ("receipt_conflict", "cost_exceeded", "external_id_reused", "evidence_reused"):
                raise Hold(run["reason"], "receipt")
            observed, state, reason = rules.observe(run_id, run["job"]["cost"], run["receipt"], receipt)
            external, proof = observed.get("external_id"), observed.get("evidence_ref")
            if db.execute("SELECT 1 FROM runs WHERE external_id=? AND run_id<>?", (external, run_id)).fetchone():
                external, state, reason = None, "unknown", "external_id_reused"
            if db.execute("SELECT 1 FROM runs WHERE evidence_ref=? AND run_id<>?", (proof, run_id)).fetchone():
                proof, state, reason = None, "unknown", "evidence_reused"
            db.execute("""UPDATE runs SET state=?,external_id=?,evidence_ref=?,receipt=?,reason=?
                          WHERE run_id=?""", (state, external, proof, encode(observed), reason, run_id))
            trace.update(outcome=state, reason=reason, evidence=proof)
            if not initial and state == "unknown":
                raise Hold(reason, "receipt")
            return _public(_run(db, run_id))

    def status(self, decision_id):
        with self._operation("status", decision_id=decision_id) as (db, trace):
            row, approval = _decision(db, decision_id)
            request = one(db, "SELECT * FROM requests WHERE id=?", approval["request_id"])
            payload = json.loads(request["body"])["payload"]
            reason = self._time_reason(db, approval, payload)
            revoked = bool(row["revoked_by"])
            totals = _totals(db, approval)
            if revoked or request["withdrawn"] or request["conflict"]:
                reason = "revoked" if revoked else ("withdrawn" if request["withdrawn"] else "conflict_pending")
            if not reason and totals["cost_hold"]:
                reason = totals["cost_hold"]["reason"]
            if not reason:
                try:
                    self._stop()
                except Hold as error:
                    reason = error.args[0]
            remaining = 0 if reason else approval["limit"] - totals["reserved"] - totals["used"]
            if totals["unknown"] and not reason:
                reason = "execution_unknown"
            return dict(totals, decision_id=decision_id, limit=approval["limit"], budget=approval["budget"],
                        remaining=remaining, revoked=revoked, hold_reason=reason)
