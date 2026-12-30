"""M02-06. One integrated snapshot, two synthetic contributors, an independent reviewer."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from copy import deepcopy
from threading import Barrier
from uuid import UUID

import test_ledger
import test_parallel as fixtures
from test_ledger import REVISIONS, SAFETY, source
from thinkrelay.validation import Refusal


SNAPSHOT = dict(**REVISIONS, spec_ref="spec", conditions_ref="linux", evidence_ref="suite1")
FINDING = dict(severity="high", reproduction_ref="all-pass", evidence_ref="unexpected-id")
REVIEWER = dict(vendor="gamma", model="critic", effort="high")


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.ParallelTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.reviewer = self.case.members["r"]
        self.reviewer["grants"]["inspect"] = "work"
        self.task = self.case.registry["projects"]["A"]["task"]

    def prepare(self, *, required=True, run=True):
        self.ledger = self.case.open(create=True)
        envelope = dict(schema_version=1, project_id="A", request_id="job",
                        sent_at="2026-01-01T00:00:00Z")
        refs = dict(spec_ref="spec", policy_ref="policy", deadline="2026-01-01T01:00:00Z")
        request = dict(**envelope, kind="request", message_id="req", sender="p",
                       recipient="h", reply_to=None,
                       payload=dict(**refs, scope_ref="work", goal_ref="goal", criteria_ref="checks",
                                    exclusions_ref="excluded", task_ids=list(fixtures.OWNERS),
                                    review_required=required))
        self.ledger.receive(request, source("p"))
        self.dispatches = {}
        for i, (task, owner) in enumerate(fixtures.OWNERS.items(), 1):
            dispatch = dict(**envelope, kind="dispatch", sender="h", recipient=owner,
                            message_id=f"msg{i}", reply_to="req", dispatch_id=f"d{i}",
                            task_id=task, attempt=1,
                            owner_generation=self.case.members[owner]["generation"],
                            payload=dict(**refs, scope_ref=f"work/{task}", depends_on=[]))
            self.ledger.receive(dispatch, source("h"))
            self.dispatches[owner] = dispatch
        if run:
            self.ledger.run_parallel(["d1", "d2"], self.case.workers)

    def pin(self, snapshot=SNAPSHOT, **options):
        defaults = dict(reviewer_id="r", additional_cost=0)
        return self.ledger.pin_review("job", snapshot, **(defaults | options))

    def deliver(self, review_id, snapshot=SNAPSHOT, *, sender=None, **changes):
        params = dict(review_id=review_id, snapshot=snapshot, message_id=f"m-{review_id}",
                      verdict="pass", evidence_ref="assessment", findings=[])
        return self.ledger.receive_review("job", source("r") if sender is None else sender,
                                          **(params | changes))

    def verify(self, review_id, index=1, snapshot=SNAPSHOT, **changes):
        refs = dict(review_ref=review_id, target_sha=snapshot["target_sha"],
                    tests_ref=snapshot["evidence_ref"], artifact_ref=f"patch-s{index}")
        return self.ledger.verify(f"d{index}", **(refs | changes))

    def check(self, review_id, snapshot=SNAPSHOT, sender=None):
        return self.ledger.check_integration("job", source("p") if sender is None else sender,
                                             snapshot, review_id=review_id)

    def reports(self):
        return [m["message_id"] for m in self.ledger.outbox() if m["kind"] == "report"]

    def complete(self, **options):
        self.prepare()
        review = self.pin(**options)
        self.deliver(review)
        self.verify(review)
        self.assertTrue(self.verify(review, 2)["complete"])
        return review

    def test_integration_is_not_merge_or_push_authority(self):
        self.prepare()
        review = self.pin()
        UUID(review)
        self.ledger = self.case.open()
        self.assertEqual(self.ledger.review_history("job")[0]["state"], "pending")
        self.assertFalse(self.deliver(review)["complete"])
        self.assertFalse(self.verify(review)["complete"])
        with self.assertRaises(Refusal):
            self.check(review)
        self.assertTrue(self.verify(review, 2)["complete"])
        self.ledger = self.case.open()
        for sender in (source("h"), source("r"), dict(source("p"), generation=2)):
            with self.subTest(sender=sender), self.assertRaises(Refusal):
                self.check(review, sender=sender)
        self.assertEqual(self.check(review), dict(matched=True, review_id=review,
                                                 merge_authorized=False, push_authorized=False))
        self.assertEqual(len(self.reports()), 1)

    def test_no_report_grant_no_integration_check(self):
        review = self.complete()
        self.case.members["p"]["grants"].pop("read_report")
        self.case.members["p"]["generation"] = 2
        with self.assertRaises(Refusal):
            self.check(review, sender=dict(source("p"), generation=2))

    def test_withdrawal_blocks_completed_report_and_integration(self):
        review = self.complete()
        self.ledger.withdraw("job")
        self.ledger = self.case.open()
        with self.assertRaises(Refusal):
            self.check(review)
        self.assertEqual(self.reports(), [])

    def assert_invalidated(self, **changed):
        review = self.complete()
        self.assertEqual(len(self.reports()), 1)
        with self.assertRaises(Refusal):
            self.check(review, SNAPSHOT | changed)
        # Restoring the old values, even after a restart, cannot restore approval.
        self.ledger = self.case.open()
        with self.assertRaises(Refusal):
            self.check(review)
        self.assertEqual(self.ledger.review_history("job")[0]["state"], "invalidated")
        self.assertFalse(self.ledger.status("job")["complete"])
        self.assertEqual(self.reports(), [])

    def test_base_change(self):
        self.assert_invalidated(base_sha="c" * 40)

    def test_target_change(self):
        self.assert_invalidated(target_sha="c" * 40)

    def test_spec_change(self):
        self.assert_invalidated(spec_ref="spec2")

    def test_conditions_change(self):
        self.assert_invalidated(conditions_ref="other")

    def test_evidence_change(self):
        self.assert_invalidated(evidence_ref="suite2")

    def test_repin_at_original_sha_requires_new_verdict_and_new_report(self):
        first = self.complete()
        old_reports = self.reports()
        self.task["target_sha"] = "c" * 40
        with self.assertRaises(Refusal):
            self.check(first)
        middle = dict(SNAPSHOT, target_sha=self.task["target_sha"])
        second = self.pin(middle, previous_id=first, fix_ref="update")
        self.deliver(second, middle)
        self.task["target_sha"] = SNAPSHOT["target_sha"]
        third = self.pin(previous_id=second, fix_ref="revert")
        self.assertEqual(len({first, second, third}), 3)
        with self.assertRaises(Refusal):
            self.verify(first)
        with self.assertRaises(Refusal):
            self.verify(third)
        self.deliver(third)
        self.verify(third)
        self.verify(third, 2)
        self.assertTrue(self.check(third)["matched"])
        self.assertEqual(len(self.reports()), 1)
        self.assertNotIn(self.reports()[0], old_reports)

    def test_reject_fix_late_old_pass_then_recheck_both_artifacts(self):
        self.prepare()
        first = self.pin()
        self.deliver(first, verdict="reject", findings=[FINDING], evidence_ref="reproduced")
        with self.assertRaises(Refusal):
            self.verify(first)
        with self.assertRaises(Refusal):
            self.pin(previous_id=first, fix_ref="unchanged")
        self.task["target_sha"] = "c" * 40
        current = dict(SNAPSHOT, target_sha="c" * 40, evidence_ref="suite2")
        second = self.pin(current, previous_id=first, fix_ref="fixed")
        self.ledger = self.case.open()
        with suppress(Refusal):
            self.deliver(first, message_id="late", evidence_ref="old-approval")
        late, = [e for e in self.ledger.events("job") if e["message_id"] == "late"]
        self.assertEqual((late["review_id"], late["verdict"], late["evidence_ref"]),
                         (first, "pass", "old-approval"))
        old, new = self.ledger.review_history("job")
        self.assertEqual(old["verdict"], "reject")
        self.assertEqual(old["findings"], [FINDING])
        self.assertEqual(old["evidence_ref"], "reproduced")
        self.assertEqual(old["snapshot"], SNAPSHOT)
        self.assertEqual((new["review_id"], new["previous_id"], new["fix_ref"]),
                         (second, first, "fixed"))
        self.assertEqual(new["snapshot"], current)
        self.assertEqual(new["state"], "pending")
        self.deliver(second, current, evidence_ref="fixed-approval")
        self.assertFalse(self.verify(second, 1, current)["complete"])
        self.assertTrue(self.verify(second, 2, current)["complete"])
        self.assertTrue(self.check(second, current)["matched"])

    def test_revision_limit_cannot_be_raised_on_retry(self):
        self.prepare()
        first = self.pin(max_revisions=1)
        self.deliver(first, verdict="reject", findings=[FINDING])
        self.task["target_sha"] = "c" * 40
        changed = dict(SNAPSHOT, target_sha="c" * 40)
        for invalid in (dict(previous_id="stale", fix_ref="fixed"), dict(previous_id=first),
                        dict(previous_id=first, fix_ref="fixed", max_revisions=2)):
            with self.subTest(invalid=invalid), self.assertRaises(Refusal):
                self.pin(changed, **(dict(max_revisions=1) | invalid))
        second = self.pin(changed, previous_id=first, fix_ref="fixed", max_revisions=1)
        self.deliver(second, changed, verdict="reject", findings=[FINDING])
        self.task["target_sha"] = "d" * 40
        with self.assertRaises(Refusal):
            self.pin(dict(changed, target_sha="d" * 40), previous_id=second, fix_ref="again",
                     max_revisions=1)
        self.assertEqual(len(self.ledger.review_history("job")), 2)
        self.assertFalse(self.ledger.status("job")["complete"])

    def test_revision_limit_does_not_restore_previous_approval(self):
        review = self.complete(max_revisions=0)
        self.assertEqual(len(self.reports()), 1)
        changed = dict(SNAPSHOT, conditions_ref="new-environment")
        with self.assertRaises(Refusal) as refusal:
            self.pin(changed, previous_id=review, fix_ref="changed-env", max_revisions=0)
        self.assertEqual(refusal.exception.args[0], "revision_limit")
        self.ledger = self.case.open()
        with self.assertRaises(Refusal):
            self.check(review)
        self.assertFalse(self.ledger.status("job")["complete"])
        self.assertEqual(self.reports(), [])

    def test_missing_artifact_blocks_initial_pin(self):
        self.case.workers["s2"] = self.case.worker("s2", artifact_ref=None)
        self.prepare()
        with self.assertRaises(Refusal):
            self.pin()
        self.assertEqual(self.ledger.review_history("job"), [])

    def test_pin_validates_snapshot_and_budget(self):
        self.prepare()
        with self.assertRaises(Refusal):
            self.pin({k: v for k, v in SNAPSHOT.items() if k != "conditions_ref"})
        for invalid in (dict(extra="other"), dict(base_sha="bad"), dict(target_sha="c" * 40),
                        dict(spec_ref="unrelated"), dict(conditions_ref=""), dict(evidence_ref=None)):
            with self.subTest(invalid=invalid), self.assertRaises(Refusal):
                self.pin(SNAPSHOT | invalid)
        for cost in (None, -1, 1, 0.0, False):
            with self.subTest(cost=cost), self.assertRaises(Refusal):
                self.pin(additional_cost=cost)
        self.assertEqual(self.ledger.review_history("job"), [])

    def test_pin_and_verdict_redelivery_after_reopen(self):
        self.prepare()
        review = self.pin()
        self.ledger = self.case.open()
        self.assertEqual(self.pin(), review)
        self.assertFalse(self.deliver(review)["duplicate"])
        self.ledger = self.case.open()
        self.assertTrue(self.deliver(review)["duplicate"])
        self.assertTrue(self.deliver(review, message_id="another-copy")["duplicate"])
        history = self.ledger.review_history("job")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["state"], "pass")
        self.assertEqual(history[0]["reviewer_id"], "r")
        self.assertEqual(history[0]["profile"]["observed"],
                         dict(vendor="unknown", model="unknown", effort="unknown"))
        with self.assertRaises(Refusal):
            self.deliver(review, verdict="reject", findings=[FINDING])
        self.assertEqual(self.ledger.review_history("job")[0]["verdict"], "pass")

    def test_simultaneous_identical_pins_share_one_id(self):
        self.prepare()
        gate = Barrier(2, timeout=10)

        def pin():
            ledger = self.case.open()
            gate.wait()
            return ledger.pin_review("job", SNAPSHOT, reviewer_id="r", additional_cost=0)

        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(pin) for _ in range(2)]
            ids = [future.result() for future in futures]
        record, = self.ledger.review_history("job")
        self.assertEqual(ids, [record["review_id"]] * 2)

    def test_verdict_cannot_reuse_request_message_id_or_change_snapshot(self):
        self.prepare()
        review = self.pin()
        with self.assertRaises(Refusal):
            self.deliver(review, dict(SNAPSHOT, evidence_ref="other"))
        with self.assertRaises(Refusal):
            self.deliver(review, message_id="req")
        self.assertIsNone(self.ledger.review_history("job")[0]["verdict"])

    def test_competing_verdicts_cannot_overwrite_each_other(self):
        self.prepare()
        review = self.pin()
        gate = Barrier(2, timeout=10)

        def send(verdict):
            ledger = self.case.open()
            gate.wait()
            try:
                ledger.receive_review("job", source("r"), review_id=review, snapshot=SNAPSHOT,
                                      message_id=f"answer-{verdict}", verdict=verdict,
                                      findings=[FINDING] if verdict == "reject" else [],
                                      evidence_ref=f"proof-{verdict}")
            except Refusal:
                return None
            return verdict

        with ThreadPoolExecutor(2) as pool:
            received = list(filter(None, pool.map(send, ("pass", "reject"))))
        self.assertEqual(len(received), 1)
        record, = self.ledger.review_history("job")
        self.assertEqual(record["verdict"], received[0])
        self.assertEqual(record["evidence_ref"], f"proof-{received[0]}")

    def test_reject_needs_reproducible_findings(self):
        self.prepare()
        review = self.pin()
        for findings in ([], [dict(FINDING, evidence_ref="")], [{"severity": "high"}]):
            with self.subTest(findings=findings), self.assertRaises(Refusal):
                self.deliver(review, verdict="reject", findings=findings)
        self.assertEqual(self.ledger.review_history("job")[0]["state"], "pending")

    def test_legacy_per_task_review_cannot_bypass_integrated_review(self):
        self.prepare()
        original = fixtures.tasks(self.ledger.status("job"))["aggregate"]
        legacy = dict(self.dispatches["s1"], sender="r", recipient="h", kind="review",
                      message_id="legacy", reply_to=original["result_id"],
                      payload=dict(**REVISIONS, verdict="pass", evidence_ref="legacy-proof"))
        with self.assertRaises(Refusal):
            self.ledger.receive(legacy, source("r"))
        with self.assertRaises(Refusal):
            self.verify(None)
        with self.assertRaises(Refusal):
            self.verify("legacy-proof")

    def test_explicit_pin_blocks_old_verification_even_if_review_was_optional(self):
        self.prepare(required=False)
        review = self.pin()
        with self.assertRaises(Refusal):
            self.verify(None)
        self.deliver(review)
        for changes in (dict(artifact_ref="other"), dict(target_sha="d" * 40),
                        dict(tests_ref="stale-suite"), dict(review_ref="assessment")):
            with self.subTest(changes=changes), self.assertRaises(Refusal):
                self.verify(review, **changes)
        self.assertFalse(self.ledger.status("job")["complete"])

    def test_nonparallel_pin_disables_legacy_review(self):
        case = test_ledger.LedgerTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.request["payload"]["review_required"] = True
        case.assigned()
        case.start()
        case.send(case.result())
        self.ledger = case.ledger
        self.pin()
        legacy = case.reply("review", **REVISIONS, verdict="pass", evidence_ref="old")
        with self.assertRaises(Refusal):
            case.send(dict(legacy, sender="r", reply_to="result"))

    def test_reviewer_needs_access_to_both_scope_and_inbox(self):
        self.reviewer["grants"]["inspect"] = "src"
        self.prepare()
        with self.assertRaises(Refusal):
            self.pin()
        self.reviewer.update(generation=2, grants=dict(inspect="work", review="src"))
        with self.assertRaises(Refusal):
            self.pin()

    def test_only_current_reviewer_can_submit(self):
        self.prepare()
        review = self.pin()
        for sender in (source("h"), dict(source("r"), session="A-s1"),
                       dict(source("r"), generation=2), dict(source("r"), project_id="B")):
            with self.subTest(sender=sender), self.assertRaises(Refusal):
                self.deliver(review, sender=sender)
        self.reviewer["generation"] = 2
        with self.assertRaises(Refusal):
            self.deliver(review)
        with self.assertRaises(Refusal):
            self.deliver(review, sender=dict(source("r"), generation=2))
        self.assertNotEqual(self.ledger.review_history("job")[0]["state"], "pass")

    def test_historical_worker_session_is_not_an_independent_reviewer(self):
        self.prepare()
        self.case.members["s2"].update(generation=4, session="A-next")
        self.task["implementers"] = ["A-s1", "A-next"]
        self.reviewer.update(session="A-s2", generation=2)
        self.ledger = self.case.open()
        with self.assertRaises(Refusal):
            self.pin()

    def test_superseded_reviewer_cannot_submit_through_stale_handle(self):
        self.prepare()
        review = self.pin()
        self.case.registry = deepcopy(self.case.registry)
        replacement = self.case.registry["projects"]["A"]["members"]["r"]
        replacement.update(session="replacement", generation=2)
        current = self.case.open()
        with self.assertRaises(Refusal):
            self.deliver(review)
        self.assertNotEqual(current.review_history("job")[0]["state"], "pass")

    def configure_reviewer(self, profile):
        self.case.policy["roles"]["reviewer"] = fixtures.rule(profile)
        self.case.capabilities["r"] = [fixtures.capability(profile)]

    def test_observed_independent_vendor(self):
        self.configure_reviewer(REVIEWER)
        self.prepare()
        review = self.pin(separation="vendor")
        self.deliver(review, observed=REVIEWER)
        record, = self.case.open().review_history("job")
        self.assertEqual(record["state"], "pass")
        self.assertEqual(record["profile"]["observed"], REVIEWER)
        self.assertEqual(record["profile"]["selected"], REVIEWER)

    def test_only_an_authorized_observed_alternative_can_pass(self):
        alternative = dict(REVIEWER, vendor="other", model="backup")
        self.configure_reviewer(REVIEWER)
        self.case.policy["roles"]["reviewer"]["alternatives"] = [alternative]
        self.case.capabilities["r"] = [fixtures.capability(alternative)]
        self.prepare()
        review = self.pin(separation="vendor")
        self.deliver(review, observed=alternative, message_id="confirmed")
        profile = self.ledger.review_history("job")[0]["profile"]
        self.assertEqual(profile["requested"], REVIEWER)
        self.assertEqual(profile["selected"], alternative)
        self.assertEqual(profile["observed"], alternative)

    def test_reviewer_capability_cost_overrides_zero_claim(self):
        self.configure_reviewer(REVIEWER)
        self.case.capabilities["r"][0]["additional_cost"] = 1
        self.prepare()
        with self.assertRaises(Refusal):
            self.pin()

    def test_missing_observation_can_be_completed_with_matching_evidence(self):
        self.configure_reviewer(REVIEWER)
        self.prepare()
        review = self.pin(separation="vendor")
        with self.assertRaises(Refusal) as refusal:
            self.deliver(review, observed=None)
        self.assertEqual(refusal.exception.args[0], "unconfirmed_profile")
        self.ledger = self.case.open()
        self.assertEqual(self.ledger.review_history("job")[0]["state"], "pending")
        self.deliver(review, observed=REVIEWER)
        self.assertEqual(self.ledger.review_history("job")[0]["state"], "pass")

    def test_known_mismatch_cannot_be_erased_by_reusing_delivery_id(self):
        self.configure_reviewer(REVIEWER)
        self.prepare()
        review = self.pin(separation="vendor")
        with self.assertRaises(Refusal) as refusal:
            self.deliver(review, observed=fixtures.TEST)
        self.assertEqual(refusal.exception.args[0], "evidence_mismatch")
        self.ledger = self.case.open()
        with self.assertRaises(Refusal):
            self.deliver(review, observed=REVIEWER)
        record, = self.ledger.review_history("job")
        self.assertEqual(record["state"], "invalidated")
        self.assertEqual(record["profile"]["observation_status"], "mismatch")
        self.assertEqual(record["profile"]["conflicting_observation"], fixtures.TEST)

    def test_reviewer_model_cannot_match_second_contributor(self):
        self.configure_reviewer(dict(fixtures.TEST, effort="high"))
        self.prepare()
        with self.assertRaises(Refusal):
            self.pin(separation="model")

    def test_distinct_model_on_same_vendor_does_not_meet_vendor_requirement(self):
        self.configure_reviewer(dict(REVIEWER, vendor=fixtures.CODE["vendor"]))
        self.prepare()
        with self.assertRaises(Refusal):
            self.pin(separation="vendor")

    def test_unknown_contributor_model_blocks_mandatory_separation(self):
        self.configure_reviewer(REVIEWER)
        self.case.policy["roles"]["spoke"]["require_observation"] = False
        self.case.workers["s2"] = self.case.worker("s2", observed=None)
        self.prepare()
        self.assertEqual(self.ledger.status("job")["state"], "reported")
        with self.assertRaises(Refusal):
            self.pin(separation="model")

    def assert_retry_history_blocks_review(self, observed):
        self.case.policy["tasks"]["aggregate"]["alternatives"] = [fixtures.TEST]
        self.case.capabilities["s1"].append(fixtures.capability(fixtures.TEST))
        self.prepare(run=False)
        self.case.workers["s1"] = self.case.worker("s1", state="failed", observed=observed)
        self.ledger.run_parallel(["d1", "d2"], self.case.workers)
        self.case.capabilities["s1"][0]["selectable"] = False
        retry = dict(self.dispatches["s1"], dispatch_id="d3", attempt=2, message_id="retry")
        self.ledger.retry(retry, **SAFETY)
        self.case.workers["s1"] = self.case.worker("s1")
        status = self.ledger.run_parallel(["d3"], self.case.workers)
        self.assertEqual(status["state"], "reported")
        for task in status["tasks"]:
            self.assertEqual(task["profile"]["observed"], fixtures.TEST)
        with self.assertRaises(Refusal):
            self.pin(separation="vendor")

    def test_reviewer_cannot_share_vendor_of_a_failed_attempt(self):
        self.configure_reviewer(dict(REVIEWER, vendor=fixtures.CODE["vendor"]))
        self.assert_retry_history_blocks_review(fixtures.CODE)

    def test_unobserved_failed_attempt_also_blocks_vendor_separation(self):
        self.configure_reviewer(REVIEWER)
        self.case.policy["tasks"]["aggregate"]["require_observation"] = False
        self.assert_retry_history_blocks_review(None)
