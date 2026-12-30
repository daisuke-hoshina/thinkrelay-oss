"""依頼ごとに統合候補を固定し、判定を成果の検証と統合直前の照合に結び付ける。"""

import json
from contextlib import contextmanager
from uuid import uuid4

from .messages import authorize, encode, timestamp
from .profiles import observe_profile, observed_values, require_free_candidates, select_profile
from .storage import Store, active, delivery, one, profile_for
from .validation import Deny, Hold, Refusal, fields, identifier, identifiers, revision_pair, version


def _snapshot(value):
    fields(value, "snapshot", "base_sha", "target_sha", "spec_ref", "conditions_ref", "evidence_ref")
    revision_pair(value, "snapshot")
    identifiers(value, "snapshot", "spec_ref", "conditions_ref", "evidence_ref")


def _decode(row):
    review = dict(row)
    for key in ("snapshot", "reviewer", "profile", "findings"):
        review[key] = json.loads(row[key])
    review["reviewer_id"] = review["reviewer"]["member_id"]
    return review


def latest(db, request_id):
    row = db.execute("SELECT * FROM reviews WHERE request_id=? ORDER BY revision DESC LIMIT 1",
                     (request_id,)).fetchone()
    return _decode(row) if row else None


def _selection(project, reviewer_id, separation):
    profile = dict(requested=None, selected=None, observed=observed_values(None), observation_status="unknown")
    if "parallel" in project:
        config = project["parallel"]
        policy = config["policy"]
        override = policy["tasks"].get("review", {})
        if not isinstance(override, dict):
            raise Hold("invalid_rule", "policy.tasks.review")
        if "reviewer" in policy["roles"] or override.get("role") == "reviewer":
            capabilities = config["capabilities"].get(reviewer_id, [])
            profile.update(select_profile(policy, capabilities, role="reviewer", task_id="review"))
            if separation != "session" and not any(
                item["observable"] is True and all(item[k] == v for k, v in profile["selected"].items())
                for item in capabilities
            ):
                raise Hold("not_observable", "registry.parallel.capabilities")
        elif reviewer_id in config["capabilities"]:
            require_free_candidates(config["capabilities"][reviewer_id])
    if separation != "session" and not profile["selected"]:
        raise Hold("profile_not_configured", "reviewer")
    return profile


def _separation(db, request_id, separation, selected):
    """判定者の選択と、失敗・再試行を含む全実行先の観測を比較する。"""
    if separation == "session":
        return
    for (did,) in db.execute("SELECT dispatch_id FROM claims WHERE request_id=?", (request_id,)):
        profile = profile_for(db, did)
        value = profile and profile.get("observed", {}).get(separation)
        if not value or value == "unknown":
            raise Hold("unconfirmed_profile", "ledger.profiles")
        if value == selected[separation]:
            raise Deny("insufficient_separation", "reviewer", "ledger.profiles")


class ReviewLedger(Store):
    @property
    def project(self):
        return self.registry["projects"][self.project_id]

    def _review_authority(self, db, request, reviewer, snapshot):
        project = self.project
        scope = json.loads(request["body"])["payload"]["scope_ref"]
        for operation, path in (("inspect", scope), ("review", project["inbox"])):
            try:
                authorize(self.registry, reviewer, self.project_id, "reviewer", operation, path,
                          project["task"]["generation"], base_sha=snapshot["base_sha"],
                          target_sha=snapshot["target_sha"])
            except Deny as error:
                error.review_operation = operation
                raise
        if db.execute("SELECT 1 FROM dispatches WHERE request_id=? AND owner_session=?",
                      (request["id"], reviewer["session"])).fetchone():
            raise Deny("self_review", "source.session")
        if "parallel" in project and request["policy"] != encode(project["parallel"]["policy"]):
            raise Hold("changed_policy", "registry.parallel.policy")

    def _current_review(self, db, review):
        """登録の変化は誤配送と区別し、拒否時も旧判定の失効を確定する。"""
        request = active(db, review["request_id"])
        try:
            self._review_authority(db, request, review["reviewer"], review["snapshot"])
        except Refusal as error:
            error.invalid_review = review
            raise

    def _status(self, db, request_id):
        review = latest(db, request_id)
        if review and review["state"] in ("pending", "pass"):
            request = one(db, "SELECT * FROM requests WHERE id=?", request_id)
            try:
                self._review_authority(db, request, review["reviewer"], review["snapshot"])
            except Refusal as error:
                self._invalidate(db, review, error.args[0])
                review["state"] = "invalidated"
        status = super()._status(db, request_id)
        if review:
            status.update(review_id=review["review_id"], review_state=review["state"])
            if (review["state"] != "pass" or any(
                    t["review_ref"] != review["review_id"] or t["tests_ref"] != review["snapshot"]["evidence_ref"]
                    for t in status["tasks"])):
                status["complete"] = False
        return status

    def review_history(self, request_id):
        with self._transaction(request_id) as db:
            one(db, "SELECT 1 FROM requests WHERE id=?", request_id)
            return [_decode(row) for row in db.execute(
                "SELECT * FROM reviews WHERE request_id=? ORDER BY revision", (request_id,))]

    @contextmanager
    def _pinning(self, request_id, snapshot, previous_id, fix_ref, reviewer_id):
        with self._transaction(request_id) as db:
            request = active(db, request_id)
            old = latest(db, request_id)
            authorized = False
            try:
                authorize(self.registry, self.hub, self.project_id, "hub", "assign",
                          self.project["store"], self.project["task"]["generation"])
                _snapshot(snapshot)
                authorized = True
                yield db, request, old
            except Refusal as error:
                # 対象の変更を確認済みなら、上限等で再固定を保留しても旧合格は失効する。
                if (authorized and old and previous_id == old["review_id"] and identifier(fix_ref)
                        and old["snapshot"] != snapshot):
                    error.invalid_review = old
                elif old and old["state"] in ("pending", "pass"):
                    # 有効な固定に対する余分な依頼の拒否は、進行中の検査に影響させない。
                    raise
                project = f"registry.projects.{self.project_id}"
                if error.args[0] == "cost_unverified":
                    error.pin_blocked = ("additional_cost" if error.args[1] == "additional_cost"
                                         else f"{project}.parallel.capabilities.{reviewer_id}")
                elif error.args[0] in ("not_granted", "outside_grant", "protected_area", "wrong_area"):
                    member = reviewer_id if authorized else self.hub["member_id"]
                    operation = getattr(error, "review_operation", "assign")
                    error.pin_blocked = f"{project}.members.{member}.grants.{operation}"
                raise

    def pin_review(self, request_id, snapshot, *, reviewer_id, additional_cost, previous_id=None,
                   fix_ref=None, max_revisions=2, separation="session"):
        """同一の再送は同じ固定 ID を返す。対象の差し替えには直前の固定 ID が必要。"""
        if not identifier(request_id) or not identifier(reviewer_id):
            raise Hold("invalid_id", "review")
        with self._pinning(request_id, snapshot, previous_id, fix_ref, reviewer_id) as (db, request, old):
            if type(additional_cost) is not int or additional_cost != 0:
                raise Hold("cost_unverified", "additional_cost")
            if type(max_revisions) is not int or max_revisions < 0:
                raise Hold("invalid_limit", "max_revisions")
            if separation not in ("session", "model", "vendor"):
                raise Hold("invalid_separation", "separation")
            payload = json.loads(request["body"])["payload"]
            member = self.project["members"].get(reviewer_id)
            if not member:
                raise Deny("unregistered_member", "reviewer_id")
            reviewer = dict(schema_version=1, project_id=self.project_id, member_id=reviewer_id,
                            session=member["session"], generation=member["generation"])
            self._review_authority(db, request, reviewer, snapshot)
            revision = 0
            if old:
                if old["max_revisions"] != max_revisions or old["separation"] != separation:
                    raise Deny("changed_policy", "review")
                if (old["state"] != "invalidated" and previous_id == old["previous_id"]
                        and fix_ref == old["fix_ref"] and reviewer == old["reviewer"]
                        and snapshot == old["snapshot"]):
                    return old["review_id"]
                if previous_id != old["review_id"] or not identifier(fix_ref):
                    raise Deny("wrong_predecessor", "previous_id", "fix_ref")
                if old["state"] == "reject" and snapshot["target_sha"] == old["snapshot"]["target_sha"]:
                    raise Deny("unchanged_target", "snapshot.target_sha")
                revision = old["revision"] + 1
                if revision > max_revisions:
                    raise Hold("revision_limit", "max_revisions")
            else:
                if previous_id is not None or fix_ref is not None or snapshot["spec_ref"] != payload["spec_ref"]:
                    raise Deny("request_mismatch", "snapshot.spec_ref", "previous_id")
                for task in self._status(db, request_id)["tasks"]:
                    if (task["state"] != "reported" or not task["artifact_ref"] or task["review_ref"]
                            or task["target_sha"] != snapshot["target_sha"]):
                        raise Hold("missing_artifacts", "task")
            if self._now() >= timestamp(payload["deadline"]):
                raise Hold("expired", "payload.deadline")
            profile = _selection(self.project, reviewer_id, separation)
            _separation(db, request_id, separation, profile["selected"])
            if old:
                self._invalidate(db, old, "superseded")
            key = str(uuid4())
            db.execute("""INSERT INTO reviews(review_id,request_id,revision,snapshot,previous_id,
                          fix_ref,max_revisions,separation,reviewer,profile,additional_cost)
                          VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                       (key, request_id, revision, encode(snapshot), previous_id, fix_ref,
                        max_revisions, separation, encode(reviewer), encode(profile), additional_cost))
            self._event(db, "review_pinned", request_id, review_id=key, evidence=fix_ref)
            return key

    def receive_review(self, request_id, source, *, review_id, snapshot, message_id, verdict,
                       evidence_ref, findings, observed=None):
        if not all(map(identifier, (request_id, review_id, message_id, evidence_ref))):
            raise Hold("invalid_id", "review")
        with self._transaction(request_id, message_id=message_id) as db:
            _snapshot(snapshot)
            if verdict not in ("pass", "reject") or not isinstance(findings, list):
                raise Hold("invalid_verdict", "review")
            if bool(findings) != (verdict == "reject"):
                raise Hold("inconsistent_findings", "review.findings")
            for finding in findings:
                fields(finding, "finding", "severity", "reproduction_ref", "evidence_ref")
                identifiers(finding, "finding", "severity", "reproduction_ref", "evidence_ref")
            row = one(db, "SELECT * FROM reviews WHERE request_id=? AND review_id=?", request_id, review_id)
            review = _decode(row)
            version(source, "source")
            if source != review["reviewer"] or type(source["generation"]) is not int:
                raise Deny("sender_mismatch", "source")
            if review["snapshot"] != snapshot:
                raise Deny("review_mismatch", "snapshot")
            try:
                if review["state"] == "invalidated" or latest(db, request_id)["review_id"] != review_id:
                    raise Deny("stale_review", "review_id")
                self._current_review(db, review)
                # 観測が足りない判定便でも、送信者・対象・判定・指摘・根拠を確定する。
                # 別便 ID の再送でも変更できるのは未観測だった項目だけ。
                body = dict(kind="pinned_review", request_id=request_id, message_id=message_id,
                            review_id=review_id, source=source, snapshot=snapshot, verdict=verdict,
                            evidence_ref=evidence_ref, findings=findings, sent_at=self._time())
                message = dict(body, observed=observed_values(observed))
                duplicate = delivery(db, message, body)
                if review["receipt_id"] and not duplicate:
                    raise Hold("review_conflict", "review_id")
            except Refusal as error:
                error.evidence_ref = evidence_ref
                error.review_id = review_id
                error.verdict = verdict
                raise
            profile, reason = self._review_observation(review, message["observed"])
            db.execute("UPDATE reviews SET receipt_id=coalesce(receipt_id, ?), profile=? WHERE review_id=?",
                       (message_id, encode(profile), review_id))
            if reason == "evidence_mismatch":
                self._invalidate(db, review, reason)
            if not reason and review["state"] == "pending":
                db.execute("""UPDATE reviews SET state=?, verdict=?, evidence_ref=?, findings=?
                              WHERE review_id=?""", (verdict, verdict, evidence_ref, encode(findings), review_id))
                duplicate = False
            action = "hold" if reason else ("duplicate" if duplicate else "review")
            self._event(db, action, request_id, message_id=message_id, evidence=evidence_ref,
                        review_id=review_id, verdict=verdict, reason=reason)
            if not reason:
                return dict(self._status(db, request_id), duplicate=duplicate)
        # 保留の応答より先に初回の便と既知の観測値を保存する。
        raise Hold(reason, "observed")

    def _review_observation(self, review, observed):
        profile = review["profile"]
        known = profile["observed"]
        merged = {k: known[k] if v == "unknown" else v for k, v in observed.items()}
        observation = (observe_profile(profile, merged) if profile["selected"] else
                       dict(observed=merged, observation_status="unknown"))
        if observation["observation_status"] == "mismatch" or any(
                value != "unknown" and value != merged[k] for k, value in known.items()):
            mismatch = dict(profile, observation_status="mismatch", conflicting_observation=observed)
            return mismatch, "evidence_mismatch"
        profile = dict(profile, **observation)
        required = review["separation"]
        if (observation["observation_status"] == "unverified"
                or required != "session" and observation["observed"][required] == "unknown"):
            return profile, "unconfirmed_profile"
        return profile, None

    def _check_verification(self, db, review, target_sha, tests_ref, review_ref):
        snapshot = review["snapshot"]
        if (review["state"] != "pass" or review["review_id"] != review_ref
                or target_sha != snapshot["target_sha"] or tests_ref != snapshot["evidence_ref"]):
            raise Hold("review_mismatch", "task.review_ref")
        self._current_review(db, review)

    def check_integration(self, request_id, source, snapshot, *, review_id):
        """本人の承認を付与せず、現 Thinking Partner の照合だけを記録する。"""
        with self._transaction(request_id) as db:
            authorize(self.registry, source, self.project_id, "thinking_partner", "read_report",
                      self.project["inbox"], self.project["task"]["generation"])
            review = latest(db, request_id)
            if not review or review["review_id"] != review_id or review["state"] != "pass":
                raise Deny("review_missing", "review_id")
            self._current_review(db, review)
            if review["snapshot"] != snapshot:
                error = Deny("review_mismatch", "snapshot")
                error.invalid_review = review
                raise error
            if not self._status(db, request_id)["complete"]:
                raise Hold("verification_pending", "task.state")
            self._event(db, "integration_matched", request_id, review_id=review_id)
            return dict(matched=True, review_id=review_id, merge_authorized=False, push_authorized=False)
