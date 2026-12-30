"""現 Hub が管理する案件内の受信・割当・起動・回収。"""

import json
from pathlib import Path
from uuid import uuid4

from .messages import SCOPE, encode, equivalent, route, task_for, timestamp, validate
from .parallel import choose, require_observation, run_batch
from .profiles import observe_profile
from .progress import monitor, summarize
from .reviews import ReviewLedger, latest
from .storage import active, delivery, one, profile_for, record_profile
from .validation import Deny, Hold, Refusal, identifier


def _original(db, table, key):
    # table はここで列挙した SQL の名前だけを内部から渡す。
    statement = {
        "requests": "SELECT body FROM requests WHERE id=?",
        "messages": "SELECT body FROM messages WHERE id=?",
        "dispatches": "SELECT body FROM dispatches WHERE id=?",
    }[table]
    row = db.execute(statement, (key,)).fetchone()
    if row is None:
        return None
    body = json.loads(row[0])
    validate(body)
    field = {"requests": "request_id", "dispatches": "dispatch_id", "messages": "message_id"}[table]
    if body[field] != key:
        raise Hold("invalid_reference", "ledger")
    return body


def _canonical(db, message):
    """原便は保持し、受領済みの同じ親への返信だけを比較用に正規化する。"""
    kind = message["kind"]
    if kind == "request":
        return message
    row = one(db, "SELECT original_id FROM messages WHERE id=?", message["reply_to"])
    parent = _original(db, "messages", row[0])
    expected = {"dispatch": "request", "review": "result"}.get(kind, "dispatch")
    keys = ["project_id", "request_id"]
    if expected != "request":
        keys.extend(("task_id", "dispatch_id", "attempt", "owner_generation"))
    if not parent or parent["kind"] != expected or any(parent[key] != message[key] for key in keys):
        raise Deny("wrong_reply", "message.reply_to")
    return dict(message, reply_to=row[0])


class Ledger(ReviewLedger):
    """信頼済みの登録と現 Hub を指定する。create=True は初回の作成時だけ。"""

    def _reply(self, db, message, kind, payload):
        reply = dict(schema_version=1, project_id=self.project_id, message_id=uuid4().hex,
                     request_id=message["request_id"], sender=self.hub["member_id"],
                     recipient=message["sender"], kind=kind, reply_to=message["message_id"],
                     sent_at=self._time(), payload=payload)
        db.execute("INSERT INTO outbox(id,body) VALUES (?,?)", (reply["message_id"], encode(reply)))

    def receive(self, message, sender_source):
        return self._receive(message, sender_source)

    def progress(self, request_id):
        """回収状況と必要な判断を同一時点で読み出す。取得不能は Refusal。"""
        with self._transaction(request_id) as db:
            return summarize(db, self._status(db, request_id), _original(db, "requests", request_id),
                             latest(db, request_id))

    def retry(self, message, *, stopped, side_effects_checked, authorized, safe, evidence_ref):
        if not all(flag is True for flag in (stopped, side_effects_checked, authorized, safe)):
            raise Hold("retry_not_safe", "retry")
        if not identifier(evidence_ref) or not isinstance(message, dict) or message.get("kind") != "dispatch":
            raise Hold("invalid_retry", "retry")
        return self._receive(message, self.hub, evidence_ref)

    def _reply_hubs(self, db, dispatch):
        # 当初の担当と、実際に起動権を取得した担当が異なる場合がある。
        hubs = {dispatch["sender"], self.hub["member_id"]}
        claim = db.execute("SELECT hub FROM claims WHERE dispatch_id=?",
                           (dispatch["dispatch_id"],)).fetchone()
        if claim:
            hubs.add(claim[0])
        return hubs

    def _late_evidence(self, db, message, source):
        """旧担当の遅着便は、当時の経路・親便と一致する証拠参照だけを保存する。"""
        if message["kind"] not in ("progress", "result") or not isinstance(source, dict):
            return None
        did = message["dispatch_id"]
        dispatch = _original(db, "dispatches", did)
        owner = task_for(self.project, message["task_id"])
        if (not dispatch or (dispatch["owner_generation"] >= owner["generation"]
                             and message["recipient"] == self.hub["member_id"])):
            return None
        session = one(db, "SELECT owner_session FROM dispatches WHERE id=?", did)[0]
        expected = dict(schema_version=1, project_id=self.project_id, session=session,
                        member_id=dispatch["recipient"], generation=dispatch["owner_generation"])
        if (source != expected or type(source["generation"]) is not int
                or type(source["schema_version"]) is not int or message["sender"] != expected["member_id"]
                or message["recipient"] not in self._reply_hubs(db, dispatch)):
            return None
        try:
            if _canonical(db, message)["reply_to"] == dispatch["message_id"]:
                return message["payload"]["evidence_ref"]
        except Deny:
            pass

    def _receive(self, message, source, retry_ref=None, confirmed=False):
        validate(message)
        kind = message["kind"]
        key = message["message_id"]
        rid = message["request_id"]
        did = message.get("dispatch_id")
        with self._transaction(rid, did, key) as db:
            if confirmed:
                dispatch = _original(db, "dispatches", did)
                if (not dispatch or message["sender"] != dispatch["recipient"]
                        or message["recipient"] not in self._reply_hubs(db, dispatch)):
                    raise Deny("assignment_mismatch", "message.sender")
            else:
                try:
                    route(self.registry, self.hub, message, source)
                except Deny as error:
                    error.evidence_ref = self._late_evidence(db, message, source)
                    raise
            body = _canonical(db, message)
            if kind == "review" and (latest(db, rid) or (
                    "parallel" in self.project and _original(db, "requests", rid)["payload"]["review_required"])):
                raise Deny("pinned_review_required", "message.kind")
            # 経路検査済みの Hub 交代は同一便の内容変更と区別する。原便は保持する。
            hub_field = "sender" if kind == "dispatch" else "recipient"
            duplicate = delivery(db, message, {k: v for k, v in body.items() if k != hub_field})
            if not duplicate:
                if kind == "request":
                    self._request(db, message, source)
                elif kind == "dispatch":
                    self._assign(db, body, retry_ref)
                else:
                    self._notification(db, body, confirmed)
            action = "reconciled_result" if confirmed else kind
            evidence = message["payload"].get("evidence_ref", retry_ref)
            self._event(db, "duplicate" if duplicate else action, rid, did, key, evidence)
            status = dict(self._status(db, rid), duplicate=duplicate)
        if kind == "result" and not duplicate:
            self.checkpoint("after_result")
        return status

    def _request(self, db, message, source):
        rid = message["request_id"]
        previous = _original(db, "requests", rid)
        if previous:
            if not equivalent(previous, message):
                raise Hold("request_conflict", "message.request_id")
            return True
        policy = None
        if "parallel" in self.project:
            policy = encode(self.project["parallel"]["policy"])
            scope = Path(message["payload"]["scope_ref"])
            if scope.is_absolute() or ".." in scope.parts:
                raise Deny("invalid_scope", "payload.scope_ref")
            for task_id in message["payload"]["task_ids"]:
                owner = task_for(self.project, task_id)["owner"]
                area = Path(self.project["members"][owner]["grants"]["edit"])
                if not area.is_relative_to(scope):
                    raise Deny("outside_request", "payload.scope_ref")
        db.execute("INSERT INTO requests(id,body,policy,partner) VALUES (?,?,?,?)",
                   (rid, encode(message), policy, encode(source)))
        db.executemany("INSERT INTO tasks(request_id,task_id) VALUES (?,?)",
                       ((rid, task_id) for task_id in message["payload"]["task_ids"]))
        self._reply(db, message, "ack", {})
        return False

    def _assign(self, db, message, retry_ref):
        rid, tid, did = message["request_id"], message["task_id"], message["dispatch_id"]
        previous = _original(db, "dispatches", did)
        if previous:
            if not equivalent(previous, message):
                raise Hold("dispatch_conflict", "message.dispatch_id")
            return True
        active(db, rid)
        request = _original(db, "requests", rid)
        task = one(db, "SELECT * FROM tasks WHERE request_id=? AND task_id=?", rid, tid)
        scope = message["payload"]
        expected = request["payload"]
        if "parallel" in self.project:
            if not Path(scope["scope_ref"]).is_relative_to(expected["scope_ref"]):
                raise Deny("outside_request", "payload.scope_ref")
            expected = dict(expected, scope_ref=scope["scope_ref"])
        if any(scope[key] != expected[key] for key in SCOPE):
            raise Deny("scope_mismatch", "payload")
        if any(dep == tid or dep not in request["payload"]["task_ids"] for dep in scope["depends_on"]):
            raise Deny("invalid_dependency", "payload.depends_on")
        attempt = message["attempt"]
        owner = message["owner_generation"]
        if task["dispatch_id"]:
            old = _original(db, "dispatches", task["dispatch_id"])
            if old["payload"] != scope:
                raise Hold("dispatch_conflict", "payload")
        if retry_ref:
            if task["state"] != "failed" or attempt != task["attempt"] + 1 or attempt > 3:
                raise Deny("invalid_retry", "task.attempt")
            require_observation(db, self.project, task["dispatch_id"])
            if self._now() >= timestamp(scope["deadline"]):
                raise Hold("expired", "payload.deadline")
        elif task["state"] == "created":
            if attempt != 1:
                raise Deny("invalid_attempt", "message.attempt")
        elif (task["state"] not in ("assigned", "held") or owner <= task["owner_generation"]
              or attempt != task["attempt"]):
            raise Deny("already_assigned", "task.dispatch_id")
        owner_session = self.registry["projects"][self.project_id]["members"][message["recipient"]]["session"]
        first_sent, started, reason, escalated = message["sent_at"], None, None, None
        if task["attempt"] == attempt:
            # 担当の交代は新しい試行ではない。受領だけは新担当から改めて確かめる。
            first_sent, started, reason, escalated = one(
                db, "SELECT first_sent_at,reconcile_started_at,investigation,escalated_at FROM dispatches WHERE id=?",
                task["dispatch_id"])
        db.execute("""INSERT INTO dispatches(id,body,owner_session,request_id,first_sent_at,
                      reconcile_started_at,investigation,escalated_at) VALUES (?,?,?,?,?,?,?,?)""",
                   (did, encode(message), owner_session, rid, first_sent, started, reason, escalated))
        db.execute("""UPDATE tasks SET state='assigned', dispatch_id=?, attempt=?, owner_generation=?,
                      launch_id=NULL, run_id=NULL, evidence_ref=NULL, hold_reason=NULL
                      WHERE request_id=? AND task_id=?""",
                   (did, attempt, owner, rid, tid))
        return False

    def _current(self, db, did, *, claimed=False):
        if not identifier(did):
            raise Hold("invalid_id", "dispatch_id")
        task = one(db, "SELECT * FROM tasks WHERE dispatch_id=?", did)
        current = task_for(self.project, task["task_id"])
        if claimed:
            # 引き継いだ Hub は、起動権を確定した元の試行に限り旧担当分を照合できる。
            one(db, """SELECT 1 FROM claims WHERE dispatch_id=? AND request_id=?
                       AND task_id=? AND attempt=? AND launch_id IS ?""",
                did, task["request_id"], task["task_id"], task["attempt"], task["launch_id"])
        if task["owner_generation"] > current["generation"] or (
                not claimed and task["owner_generation"] != current["generation"]):
            raise Deny("stale_owner", "task.owner_generation")
        return task

    def _notification(self, db, message, confirmed=False):
        did = message["dispatch_id"]
        task = self._current(db, did, claimed=confirmed or message["kind"] == "review")
        if any(task[k] != message[k] for k in ("request_id", "task_id", "attempt", "owner_generation")):
            raise Deny("assignment_mismatch", "message.dispatch_id")
        kind, payload = message["kind"], message["payload"]
        if kind == "review":
            session = self.registry["projects"][self.project_id]["members"][message["sender"]]["session"]
            if session == one(db, "SELECT owner_session FROM dispatches WHERE id=?", did)[0]:
                raise Deny("self_review", "source.session")
            if (task["state"] != "reported" or not task["artifact_ref"]
                    or task["result_id"] != message["reply_to"] or task["target_sha"] != payload["target_sha"]):
                raise Deny("wrong_review", "message.reply_to")
            if task["review_ref"]:
                if equivalent(_original(db, "messages", task["review_ref"]), message):
                    return True
                raise Hold("review_conflict", "task.review_ref")
            db.execute("UPDATE tasks SET review_ref=? WHERE dispatch_id=?",
                       (message["message_id"], did))
            return False
        if message["reply_to"] != _original(db, "dispatches", did)["message_id"]:
            raise Deny("wrong_reply", "message.reply_to")
        now = self._now().isoformat().replace("+00:00", "Z")
        db.execute("""UPDATE dispatches SET receipt_at=coalesce(receipt_at,?),
                      ack_at=coalesce(ack_at,?), progress_ref=coalesce(?,progress_ref) WHERE id=?""",
                   (now, now if kind == "ack" else None, payload.get("evidence_ref"), did))
        if kind in ("ack", "progress"):
            return False
        require_observation(db, self.project, did)
        if task["result_id"]:
            old = _original(db, "messages", task["result_id"])
            if equivalent(old, message):
                return True
            if (task["state"] != "reported" or task["artifact_ref"] or not payload["artifact_ref"]
                    or old["payload"] != dict(payload, artifact_ref=None)):
                raise Hold("result_conflict", "payload")
        elif task["state"] != "running" or task["run_id"] != payload["run_id"]:
            raise Deny("unconfirmed_run", "payload.run_id")
        target = self.registry["projects"][self.project_id]["task"]["target_sha"]
        if payload["target_sha"] != target:
            raise Deny("revision_mismatch", "payload.target_sha")
        db.execute("""UPDATE tasks SET state='reported', result_id=?, evidence_ref=?,
                      artifact_ref=?, target_sha=? WHERE dispatch_id=?""",
                   (message["message_id"], payload["evidence_ref"], payload["artifact_ref"], target, did))
        return False

    def withdraw(self, request_id):
        with self._transaction(request_id) as db:
            db.execute("UPDATE requests SET withdrawn=1 WHERE id=?", (request_id,))
            self._event(db, "withdraw", request_id)
            return self._status(db, request_id)

    def verify(self, dispatch_id, *, artifact_ref, target_sha, tests_ref, review_ref=None):
        with self._transaction(dispatch_id=dispatch_id) as db:
            task = self._current(db, dispatch_id, claimed=True)
            require_observation(db, self.project, dispatch_id)
            rid = task["request_id"]
            active(db, rid)
            request = _original(db, "requests", rid)
            current = self.registry["projects"][self.project_id]["task"]
            if (task["state"] != "reported" or not identifier(artifact_ref) or not identifier(tests_ref)
                    or artifact_ref != task["artifact_ref"]):
                raise Hold("missing_artifacts", "task")
            pinned = latest(db, rid)
            if pinned:
                self._check_verification(db, pinned, target_sha, tests_ref, review_ref)
            elif "parallel" in self.project and request["payload"]["review_required"]:
                raise Hold("pinned_review_required", "task.review_ref")
            elif target_sha != task["target_sha"] or current["target_sha"] != target_sha:
                raise Hold("missing_artifacts", "task")
            elif task["review_ref"]:
                review = _original(db, "messages", task["review_ref"])["payload"]
                if (review["verdict"] != "pass" or review["evidence_ref"] != review_ref
                        or review["base_sha"] != current["base_sha"] or review["target_sha"] != target_sha):
                    raise Hold("review_mismatch", "task.review_ref")
            elif request["payload"]["review_required"] or review_ref is not None:
                raise Hold("review_missing", "task.review_ref")
            db.execute("UPDATE tasks SET state='verified', tests_ref=?, review_ref=? WHERE dispatch_id=?",
                       (tests_ref, review_ref if pinned else task["review_ref"], dispatch_id))
            self._event(db, "verified", rid, dispatch_id, evidence=tests_ref,
                        review_id=review_ref if pinned else None)
            status = self._status(db, rid)
            if status["complete"]:
                payload = summarize(db, status, request, pinned)
                if pinned:
                    payload.update(snapshot=pinned["snapshot"], verdict=pinned["verdict"],
                                   review_evidence_ref=pinned["evidence_ref"])
                self._reply(db, request, "report", payload)
            return status

    def _ready(self, db, did, cost, states):
        task = self._current(db, did)
        rid = task["request_id"]
        active(db, rid)
        if task["state"] not in states:
            raise Deny("already_claimed", "task.state")
        dispatch = _original(db, "dispatches", did)
        if (not dispatch or dispatch["kind"] != "dispatch"
                or any(dispatch[k] != task[k] for k in ("request_id", "task_id", "attempt", "owner_generation"))
                or dispatch != _canonical(db, _original(db, "messages", dispatch["message_id"]))):
            raise Hold("inconsistent_dispatch", "ledger.dispatches")
        # 原割当と親便を照合した後だけ、新 Hub の権限で同じ割当を引き継ぐ。
        dispatch = dict(dispatch, sender=self.hub["member_id"])
        try:
            route(self.registry, self.hub, dispatch, self.hub)
        except Refusal as error:
            # 検査済みの割当を起動できなかったときだけ保留する。誤配送は該当しない。
            error.blocked_dispatch = did
            raise
        if type(cost) is not int or cost != 0:
            raise Hold("cost_unverified", "cost")
        if self._now() >= timestamp(dispatch["payload"]["deadline"]):
            raise Hold("expired", "payload.deadline")
        for dependency in dispatch["payload"]["depends_on"]:
            row = one(db, "SELECT state FROM tasks WHERE request_id=? AND task_id=?", rid, dependency)
            if row["state"] != "verified":
                raise Hold("dependencies_pending", "payload.depends_on")
        return dispatch

    def claim(self, dispatch_id, *, cost):
        """起動権の取得だけを確定する。取得済みの権利で start を呼び直さない。"""
        return self._claim(dispatch_id, cost, False)

    def _claim(self, dispatch_id, cost, profiled):
        self.checkpoint("before_claim")
        with self._transaction(dispatch_id=dispatch_id) as db:
            if profiled != ("parallel" in self.project):
                raise Hold("wrong_launch_mode", "registry.parallel")
            dispatch = self._ready(db, dispatch_id, cost, ("assigned", "held"))
            if profiled:
                record_profile(db, dispatch_id, choose(db, self.project, dispatch))
            rid = dispatch["request_id"]
            launch_id = uuid4().hex if profiled else None
            db.execute("INSERT INTO claims VALUES (?,?,?,?,?,?)",
                       (dispatch_id, dispatch["attempt"], rid, dispatch["task_id"], launch_id,
                        self.hub["member_id"]))
            db.execute("""UPDATE tasks SET state='starting', launch_id=?, hold_reason=NULL
                          WHERE dispatch_id=?""", (launch_id, dispatch_id))
            self._event(db, "starting", rid, dispatch_id, evidence=launch_id)
        self.checkpoint("after_claim")
        return dispatch

    def start(self, dispatch_id, launch, *, cost):
        """起動権を先に確定する。launch は同じ台帳に再入せず、実行 ID を速やかに返す。"""
        return self._start(dispatch_id, launch, cost, False)

    def run_parallel(self, dispatch_ids, workers):
        """同じ依頼の担当ごとにローカル関数を起動し、受け取った証拠を記録する。"""
        return run_batch(self, dispatch_ids, workers)

    def _start(self, dispatch_id, launch, cost, profiled):
        self._claim(dispatch_id, cost, profiled)
        try:
            # 最終照合から引き渡しまで撤回・担当変更と直列化する。中断しても
            # 先のトランザクションで確定した starting と起動権は巻き戻らない。
            with self._transaction(dispatch_id=dispatch_id) as db:
                launch_id = self._current(db, dispatch_id, claimed=True)["launch_id"]
                if profiled and not identifier(launch_id):
                    raise Hold("missing_launch_id", "ledger.claims")
                try:
                    dispatch = self._ready(db, dispatch_id, cost, ("starting",))
                    if profiled:
                        profile = choose(db, self.project, dispatch)
                        if profile != profile_for(db, dispatch_id):
                            raise Hold("changed_profile", "registry.parallel")
                except Refusal as error:
                    # この範囲での拒否のみ、実行先を一度も呼んでいないと証明できる。
                    if profiled:
                        error.cancelled_launch = launch_id
                    raise
                try:
                    run_id = launch(dispatch, profile["selected"], launch_id) if profiled else launch(dispatch)
                except Exception as exc:
                    raise Hold("launch_unknown", "launcher") from exc
                self.checkpoint("after_launch")
                if not identifier(run_id):
                    raise Hold("launch_unknown", "launcher")
                return self._reconcile(db, dispatch_id, "running", run_id)
        except Refusal as error:
            if not hasattr(error, "cancelled_launch"):
                self._unknown(dispatch_id)
            raise

    def _unknown(self, dispatch_id=None):
        with self._transaction(dispatch_id=dispatch_id) as db:
            rows = db.execute("""SELECT request_id, dispatch_id FROM tasks
                                 WHERE state IN ('starting','running')
                                 AND (? IS NULL OR dispatch_id=?)""",
                              (dispatch_id, dispatch_id)).fetchall()
            for rid, did in rows:
                db.execute("UPDATE tasks SET state='unknown' WHERE dispatch_id=?", (did,))
                self._event(db, "unknown", rid, did)
            if dispatch_id is None:
                monitor(db, self._now())
            return [row["dispatch_id"] for row in rows]

    def recover(self):
        """旧 Hub 停止を確認した後で、起動または終了を確認できない作業を取り出す。"""
        return self._unknown()

    def recover_profile(self, dispatch_id, *, run_id, observed, evidence_ref):
        """現 Hub が起動先と照合した実行 ID・観測値・証拠参照で同一実行を回収する。"""
        if not all(map(identifier, (dispatch_id, run_id, evidence_ref))) or run_id == evidence_ref:
            raise Hold("missing_evidence", "recover_profile")
        with self._transaction(dispatch_id=dispatch_id) as db:
            task = self._current(db, dispatch_id, claimed=True)
            if "parallel" not in self.project or task["state"] != "unknown":
                raise Deny("unexpected_state", "task.state")
            if task["launch_id"] != run_id or task["run_id"] not in (None, run_id):
                raise Deny("wrong_run", "task.run_id")
            profile = profile_for(db, dispatch_id)
            if not profile or not profile.get("selected"):
                raise Hold("missing_profile", "ledger.profiles")
            if profile.get("observation_status") == "mismatch":
                raise Deny("evidence_mismatch", "ledger.profiles")
            observation = observe_profile(profile, observed)
            if observation["observation_status"] == "mismatch":
                # 後から届いた相違も消去せず、既存の観測値とは別に保存する。
                error = Hold("evidence_mismatch", "observed")
                error.profile = dict(profile, observation_status="mismatch",
                                     conflicting_observation=observation["observed"])
                error.evidence_ref = evidence_ref
                raise error
            if observation["observation_status"] != "matched":
                raise Hold("unconfirmed_profile", "observed")
            if profile.get("observation_evidence_ref", evidence_ref) != evidence_ref:
                raise Deny("evidence_mismatch", "ledger.profiles")
            for key, value in profile.get("observed", {}).items():
                if value != "unknown" and value != observation["observed"][key]:
                    raise Deny("evidence_mismatch", "observed")
            record_profile(db, dispatch_id, dict(profile, **observation,
                                                  observation_evidence_ref=evidence_ref))
            self._event(db, "profile_recovered", task["request_id"], dispatch_id,
                        evidence=evidence_ref)
            return self._reconcile(db, dispatch_id, "running", run_id)

    def reconcile(self, dispatch_id, state, evidence_ref, *, result=None):
        """実行元の証拠を照合済みの Hub だけが実行状態を確定できる。"""
        if not identifier(evidence_ref) or not identifier(dispatch_id):
            raise Hold("missing_evidence", "reconcile")
        if state == "reported":
            validate(result)
            if (result["kind"] != "result" or result["dispatch_id"] != dispatch_id
                    or result["payload"]["evidence_ref"] != evidence_ref):
                raise Deny("evidence_mismatch", "reconcile")
            return self._receive(result, self.hub, confirmed=True)
        if state not in ("running", "failed") or result is not None:
            raise Hold("missing_evidence", "reconcile")
        with self._transaction(dispatch_id=dispatch_id) as db:
            require_observation(db, self.project, dispatch_id)
            return self._reconcile(db, dispatch_id, state, evidence_ref)

    def _reconcile(self, db, did, state, evidence_ref):
        task = self._current(db, did, claimed=True)
        if state == "failed":
            require_observation(db, self.project, did)
        if task["state"] not in ("starting", "unknown", "running"):
            raise Deny("unexpected_state", "task.state")
        run_id = task["run_id"]
        if state == "running":
            if run_id not in (None, evidence_ref) or task["launch_id"] not in (None, evidence_ref):
                raise Deny("wrong_run", "task.run_id")
            run_id = evidence_ref
        db.execute("UPDATE tasks SET state=?, run_id=?, evidence_ref=?, hold_reason=NULL WHERE dispatch_id=?",
                   (state, run_id, evidence_ref, did))
        self._event(db, state, task["request_id"], did, evidence=evidence_ref)
        return self._status(db, task["request_id"])
