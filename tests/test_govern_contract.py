"""M04 の判断、権限、期限、原依頼、回数・費用を公開 API だけで検査する。"""

from datetime import timedelta
import os
from pathlib import Path
from unittest.mock import patch

from govern_support import GovernanceCase, decision, job, source
from thinkrelay.validation import Refusal


class DecisionTests(GovernanceCase):
    def test_record_reserve_use_and_reopen(self):
        self.record()
        self.reopen()
        self.record()
        before = self.totals(remaining=1)
        self.assertEqual((before["limit"], before["budget"], before["runs"]), (1, 10, []))
        key = self.reserve()
        self.reopen()
        self.run_state(key, "reserved")
        self.totals(reserved=1, reserved_cost=10, remaining=0)
        self.assertEqual(self.g.execute(key, self.launch)["state"], "verified")
        self.reopen()
        self.record()
        self.run_state(key, "verified")
        self.totals(used=1, spent=10, remaining=0)
        self.blocked(key)
        self.assertEqual(self.calls, [(key, job())])

    def test_decision_requires_all_and_only_declared_fields(self):
        for key in decision():
            partial = decision()
            del partial[key]
            with self.subTest(key=key), self.assertRaises(Refusal):
                self.g.record(self.partner, partial)
        for changes in (dict(unknown=True), dict(kind="proposed"), dict(kind="rejected"),
                        dict(kind="withdrawn"), dict(stop_rule="continue"), dict(actor="s"),
                        dict(cases=[]), dict(cases=["one", "one"]), dict(cases="one"),
                        dict(cases=["one", None]), dict(source_ref=""), dict(input_ref="../other"),
                        dict(limit=0), dict(limit=True), dict(max_cost=False), dict(budget=1.0),
                        dict(budget=-1), dict(max_cost=-1), dict(budget=2**80),
                        dict(expires_at="2030-01-01T01:00:00+00:00"),
                        dict(expires_at="2030-02-30T01:00:00Z"),
                        dict(expires_at="2030-01-01T00:00:00Z")):
            with self.subTest(changes=changes), self.assertRaises(Refusal):
                self.record(**changes)
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job())

    def test_missing_request_task_or_wrong_project(self):
        for changes in (dict(project_id="B"), dict(request_id="absent"), dict(task_id="other")):
            with self.subTest(changes=changes), self.assertRaises(Refusal):
                self.record(**changes)

    def test_request_origin_is_required_even_for_another_authorized_partner(self):
        for sender in (source("h"), source("s"), source("r"), source("q"),
                       dict(self.partner, project_id="B"), dict(self.partner, session="A-other"),
                       dict(self.partner, generation=2), dict(self.partner, generation=True),
                       dict(self.partner, schema_version=True)):
            with self.subTest(sender=sender), self.assertRaises(Refusal):
                self.g.record(sender, decision())
        self.record()
        for sender in (source("q"), source("h"), source("s")):
            with self.subTest(sender=sender), self.assertRaises(Refusal):
                self.g.revoke(sender, "D1", "withdraw")
        self.totals(remaining=1)

    def test_duplicate_id_and_source_cannot_increase_allowance(self):
        self.record()
        for changes in (dict(decision_id="D2"), dict(source_ref="new"),
                        dict(limit=2, budget=20), dict(target="other"),
                        dict(cases=["third"]), dict(decision_id="D2", operation="publish")):
            with self.subTest(changes=changes), self.assertRaises(Refusal):
                self.record(**changes)
        with self.assertRaises(Refusal):
            self.g.reserve("D2", job())
        self.assertEqual(self.g.status("D1")["limit"], 1)

    def test_old_source_cannot_be_reused_after_revocation(self):
        key = self.start()
        self.g.revoke(self.partner, "D1", "revoked-1")
        self.reopen()
        self.record()
        with self.assertRaises(Refusal):
            self.record(decision_id="D2")
        self.blocked(key)
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(case="two"))
        self.totals(remaining=0, revoked=True)

    def test_job_requires_closed_schema(self):
        self.record()
        for field in job():
            partial = job()
            del partial[field]
            with self.subTest(field=field), self.assertRaises(Refusal):
                self.g.reserve("D1", partial)
        for field in ("project_id", "request_id", "task_id", "target", "operation", "data_ref",
                      "input_ref", "case"):
            with self.subTest(field=field), self.assertRaises(Refusal):
                self.g.reserve("D1", job(**{field: "other"}))
        for changes in (dict(route="other"), dict(attempt=2), dict(attempt=True), dict(attempt=1.0),
                        dict(attempt=0), dict(cost=None), dict(cost=False), dict(cost=1.5),
                        dict(cost=-1), dict(cost=2**80), dict(cost="0")):
            with self.subTest(changes=changes), self.assertRaises(Refusal):
                self.g.reserve("D1", job(**changes))
        self.totals(remaining=1)

    def test_job_and_approval_are_fixed_when_recorded(self):
        scope = decision()
        self.g.record(self.partner, scope)
        scope["cases"].append("extra")
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(case="extra"))
        requested = job()
        key = self.g.reserve("D1", requested)["run_id"]
        requested.update(cost=0, target="wrong", operation="other")
        self.assertEqual(self.g.execute(key, self.launch)["state"], "verified")
        self.assertEqual(self.calls, [(key, job())])

    def test_new_decision_request_and_cost_cannot_repeat_an_execution(self):
        key = self.start()
        self.g.execute(key, self.launch)
        self.ledger.receive(dict(self.request, request_id="other", message_id="new"), self.partner)
        self.record(decision_id="D2", source_ref="human-2")
        self.record(decision_id="D3", source_ref="human-3", request_id="other")
        self.reopen()
        for decision_id, request_id in (("D2", "req"), ("D3", "other")):
            for cost in (0, 9, 10):
                with self.subTest(decision_id=decision_id, cost=cost), self.assertRaises(Refusal):
                    self.g.reserve(decision_id, job(request_id=request_id, cost=cost))
            self.assertEqual(self.g.status(decision_id)["runs"], [])
        self.assertEqual(self.calls, [(key, job())])

    def test_distinct_input_version_and_valid_new_decision(self):
        key = self.start()
        self.g.execute(key, self.launch)
        self.record(decision_id="D2", source_ref="human-2", input_ref="v2")
        other = self.g.reserve("D2", job(input_ref="v2"))["run_id"]
        self.assertNotEqual(key, other)
        self.assertEqual(self.g.execute(other, self.launch)["state"], "verified")
        self.assertEqual(self.calls, [(key, job()), (other, job(input_ref="v2"))])

    def test_limit_is_independent_of_cost_even_at_zero(self):
        self.record(budget=0, max_cost=0)
        key = self.reserve(cost=0)
        for _ in range(2):
            with self.assertRaises(Refusal):
                self.g.reserve("D1", job(case="two", cost=0))
            if not self.calls:
                self.assertEqual(self.g.execute(key, self.launch)["state"], "verified")
        self.totals(used=1, spent=0, remaining=0)

    def test_budget_is_reserved_and_never_refunded_for_lower_receipt(self):
        self.record(limit=2, budget=10, max_cost=7)
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(cost=8))
        key = self.reserve(cost=7)
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(case="two", cost=4))
        self.totals(reserved=1, reserved_cost=7, remaining=1)
        outcome = self.g.execute(key, lambda rid, data: dict(self.launch(rid, data), cost=1))
        self.assertEqual(outcome["state"], "verified")
        self.reopen()
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(case="two", cost=4))
        other = self.reserve(case="two", cost=3)
        self.totals(used=1, spent=7, reserved=1, reserved_cost=3, remaining=0)
        self.assertEqual(self.g.execute(other, self.launch)["state"], "verified")
        self.totals(used=2, spent=10, remaining=0)


class AuthorityTests(GovernanceCase):
    def test_authorization_failure_is_audited_on_original_request(self):
        prior = len(self.ledger.events("req"))
        with self.assertRaises(Refusal):
            self.g.record(source("q"), decision())
        self.reopen()
        self.assertTrue(any(event["reason"] for event in self.ledger.events("req")[prior:]))

    def test_inaccessible_stop_must_block_both_reservation_and_execution(self):
        key = self.start(limit=2, budget=20)

        def unavailable(original):
            def access(path, *args, **kwargs):
                if isinstance(path, (str, Path)) and Path(path).name == "STOP":
                    raise PermissionError
                return original(path, *args, **kwargs)
            return access

        with patch("os.stat", unavailable(os.stat)), patch("os.lstat", unavailable(os.lstat)):
            with self.assertRaises(Refusal):
                self.g.reserve("D1", job(case="two"))
            self.blocked(key)
        self.assertEqual(self.g.status("D1")["used"], 0)

    def test_approve_grant_required_at_the_inbox(self):
        partner = self.project["members"]["p"]
        partner.update(generation=2, session="A-new")
        partner["grants"]["approve"] = "store"
        self.partner.update(generation=2, session="A-new")
        self.reopen()
        self.ledger.receive(dict(self.request, request_id="new", message_id="m2"), self.partner)
        with self.assertRaises(Refusal):
            self.record(request_id="new")

    def test_approve_grant_loss_cannot_be_undone_by_reopening(self):
        key = self.start()
        old = self.g
        partner = self.project["members"]["p"]
        partner["generation"] = 2
        del partner["grants"]["approve"]
        self.reopen()
        self.blocked(key, governance=old)
        self.blocked(key)
        partner["generation"] = 3
        partner["grants"]["approve"] = "inbox"
        self.reopen()
        self.blocked(key)

    def test_default_hub_permissions_are_insufficient_for_reservation(self):
        del self.project["members"]["h"]["grants"]["execute"]
        self.reopen()
        self.record()
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job())

    def test_execute_must_cover_the_store(self):
        self.project["members"]["h"]["grants"]["execute"] = "src"
        self.reopen()
        self.record()
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job())

    def test_brief_execute_loss_before_restoration_invalidates_approval(self):
        key = self.start(limit=2, budget=20)
        older = self.g
        del self.project["members"]["h"]["grants"]["execute"]
        self.reopen()
        self.blocked(key, governance=older)
        # 現 Hub だけが以前の登録に戻せる。途中で Governance を呼ばなくても失効する。
        self.ledger.project["members"]["h"]["grants"]["execute"] = "store"
        self.ledger.status("req")
        self.project["members"]["h"]["grants"]["execute"] = "store"
        self.reopen()
        self.blocked(key)
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(case="two"))
        self.blocked(key, governance=older)

    def test_new_hub_registration_cannot_inherit_execution(self):
        key = self.start(limit=2, budget=20)
        older = self.g
        self.hub.update(generation=2, session="new-hub")
        self.project["members"]["h"].update(generation=2, session="new-hub")
        self.reopen()
        for governance in (older, self.g):
            self.blocked(key, governance=governance)
            with self.assertRaises(Refusal):
                governance.reserve("D1", job(case="two"))

    def test_request_withdrawal_fences_preexisting_reservation(self):
        key = self.start(limit=2, budget=20)
        self.ledger.withdraw("req")
        self.reopen()
        self.assertTrue(self.ledger.receive(self.request, self.partner)["duplicate"])
        self.blocked(key)
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(case="two"))

    def test_request_conflict_fences_preexisting_reservation(self):
        key = self.start(limit=2, budget=20)
        changed = dict(self.request["payload"], goal_ref="changed")
        with self.assertRaises(Refusal):
            self.ledger.receive(dict(self.request, message_id="conflict", payload=changed), self.partner)
        self.reopen()
        self.blocked(key)
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(case="two"))

    def test_request_deadline_checked_separately_at_execution(self):
        key = self.start(expires_at="2030-01-01T03:00:00Z")
        self.now += timedelta(hours=2)
        self.blocked(key)
        self.reopen()
        self.now -= timedelta(hours=2)
        self.blocked(key)

    def test_exact_expiry_seen_by_status_survives_clock_rollback(self):
        key = self.start(limit=2, budget=20)
        self.now += timedelta(hours=1)
        self.assertEqual(self.g.status("D1")["remaining"], 0)
        self.now -= timedelta(hours=1)
        self.reopen()
        self.blocked(key)
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(case="two"))
        self.assertEqual(self.g.status("D1")["remaining"], 0)

    def test_expiration_seen_only_on_refused_execute_cannot_be_rolled_back(self):
        key = self.start()
        self.now += timedelta(hours=1)
        self.blocked(key)
        self.now -= timedelta(seconds=1)
        self.reopen()
        self.blocked(key)

    def test_last_second_before_expiry(self):
        key = self.start()
        self.now += timedelta(minutes=59, seconds=59)
        self.assertEqual(self.g.execute(key, self.launch)["state"], "verified")

    def test_rejected_reservation_time_survives_clock_rollback(self):
        key = self.start(limit=2, budget=20)
        self.now += timedelta(hours=1)
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(case="two", project_id="B"))
        self.now -= timedelta(minutes=1)
        self.reopen()
        self.blocked(key)
        self.assertEqual(self.g.status("D1")["remaining"], 0)

    def test_cancelled_reservation_is_distinct_from_duplicate_execution(self):
        key = self.start(limit=2, budget=20)
        cancelled = self.reserve(case="two")
        self.g.execute(key, self.launch)
        with self.assertRaises(Refusal) as duplicate:
            self.g.execute(key, self.launch)
        self.g.revoke(self.partner, "D1", "cancel-next")
        self.reopen()
        with self.assertRaises(Refusal) as revoked:
            self.g.execute(cancelled, self.launch)
        self.assertNotEqual(duplicate.exception.args[0], revoked.exception.args[0])
        self.assertEqual(self.calls, [(key, job())])
        self.totals(used=1, spent=10, remaining=0, revoked=True)

    def test_stop_reason_is_visible_in_status_and_audit(self):
        key = self.start(limit=2, budget=20)
        self.stop.touch()
        with self.assertRaises(Refusal) as denied:
            self.g.execute(key, self.launch)
        self.reopen()
        reason = denied.exception.args[0]
        self.assertTrue(reason)
        self.assertEqual(self.g.status("D1").get("hold_reason"), reason)
        self.assertTrue(any(event["reason"] == reason for event in self.ledger.events("req")))
        self.assertEqual(self.calls, [])

    def assert_stop(self, key):
        self.reopen()
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(case="two"))
        self.blocked(key)
        self.assertEqual(self.g.status("D1")["used"], 0)

    def test_stop_during_reservation(self):
        key = self.start(limit=2, budget=20)
        self.stop.touch()
        self.assert_stop(key)

    def test_broken_stop_link_is_still_a_stop(self):
        key = self.start(limit=2, budget=20)
        self.stop.symlink_to(self.root / "absent")
        self.assert_stop(key)

    def test_stop_directory_is_still_a_stop(self):
        key = self.start(limit=2, budget=20)
        self.stop.mkdir()
        self.assert_stop(key)


class ReviewGateTests(GovernanceCase):
    tasks = ("t", "tests")
    review_required = True

    def verify_task(self, task):
        revisions = self.project["task"]
        common = dict(schema_version=1, project_id="A", request_id="req", task_id=task,
                      dispatch_id="dispatch-" + task, attempt=1, owner_generation=2,
                      sent_at="2030-01-01T00:00:00Z")
        fields = ("spec_ref", "policy_ref", "scope_ref", "deadline")
        scope = {key: self.request["payload"][key] for key in fields}
        dispatch = dict(common, message_id="assign-" + task, reply_to="m1", kind="dispatch",
                        sender="h", recipient="s", payload=dict(scope, depends_on=[]))
        self.ledger.receive(dispatch, self.hub)
        self.ledger.start(common["dispatch_id"], lambda _: "launch-" + task, cost=0)
        report = dict(run_id="launch-" + task, evidence_ref="report-" + task,
                      artifact_ref="patch-" + task, target_sha=revisions["target_sha"])
        self.ledger.receive(dict(common, message_id="result-" + task, reply_to="assign-" + task,
                                 kind="result", sender="s", recipient="h", payload=report), source("s"))
        review = dict(base_sha=revisions["base_sha"], target_sha=revisions["target_sha"],
                      verdict="pass", evidence_ref="approval-" + task)
        self.ledger.receive(dict(common, message_id="review-" + task, reply_to="result-" + task,
                                 kind="review", sender="r", recipient="h", payload=review), source("r"))
        self.ledger.verify(common["dispatch_id"], target_sha=report["target_sha"],
                           artifact_ref=report["artifact_ref"], review_ref=review["evidence_ref"],
                           tests_ref="tested-" + task)

    def test_whole_request_must_be_verified_before_reserving(self):
        self.record()
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job())
        self.verify_task("t")
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job())
        self.verify_task("tests")
        self.assertTrue(self.ledger.status("req")["complete"])
        key = self.reserve()
        self.assertEqual(self.g.execute(key, self.launch)["state"], "verified")

    def check_changed_review(self, **changes):
        self.record()
        for task in self.tasks:
            self.verify_task(task)
        key = self.reserve()
        self.ledger.project["task"].update(changes)
        self.blocked(key)
        self.assertEqual(self.g.status("D1")["used"], 0)

    def test_review_base_changed_after_reservation(self):
        self.check_changed_review(base_sha="c" * 40)

    def test_review_target_changed_after_reservation(self):
        self.check_changed_review(target_sha="c" * 40)

    def test_reviewer_no_longer_independent_after_reservation(self):
        self.check_changed_review(implementers=["A-s", "A-r"])

    def test_changed_target_before_reservation(self):
        self.record()
        for task in self.tasks:
            self.verify_task(task)
        self.ledger.project["task"]["target_sha"] = "c" * 40
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job())
        self.totals()

    def test_returning_to_old_target_does_not_restore_review(self):
        self.record()
        for task in self.tasks:
            self.verify_task(task)
        key = self.reserve()
        revision = self.ledger.project["task"]
        original = revision["target_sha"]
        revision["target_sha"] = "c" * 40
        self.ledger.status("req")
        revision["target_sha"] = original
        self.blocked(key)

    def test_reviewer_session_changed_since_verification(self):
        self.record()
        for task in self.tasks:
            self.verify_task(task)
        key = self.reserve()
        self.ledger.project["members"]["r"].update(generation=2, session="A-new-reviewer")
        self.blocked(key)

    def test_reviewer_permission_lost_since_verification(self):
        self.record()
        for task in self.tasks:
            self.verify_task(task)
        key = self.reserve()
        reviewer = self.ledger.project["members"]["r"]
        reviewer["generation"] = 2
        del reviewer["grants"]["review"]
        self.blocked(key)
