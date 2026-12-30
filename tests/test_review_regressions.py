"""Regression cases from the first M02-D review, using only synthetic ledgers."""

import unittest
from contextlib import suppress
from copy import deepcopy

import test_review
from test_ledger import source
from test_parallel import capability
from test_review import FINDING, REVIEWER, SNAPSHOT
from thinkrelay import Ledger
from thinkrelay.validation import Refusal


REJECTION = dict(verdict="reject", findings=[FINDING], evidence_ref="reproduced")


class ReviewRegressions(unittest.TestCase):
    def setUp(self):
        self.flow = test_review.ReviewTests()
        self.addCleanup(self.flow.doCleanups)
        self.flow.setUp()

    def pin_with_observation(self):
        flow = self.flow
        flow.configure_reviewer(REVIEWER)
        flow.prepare()
        return flow.pin(separation="vendor")

    def incomplete(self, review, **changes):
        with self.assertRaises(Refusal):
            self.flow.deliver(review, **changes)
        self.flow.ledger = self.flow.case.open()

    def assert_no_approval(self, review, **changes):
        # Exercise the whole path even when the first step is denied. A prior pass
        # must not still be usable through verify, integration, or a queued report.
        flow = self.flow
        accepted = []
        for name, action in (
            ("pass", lambda: flow.deliver(review, **changes)),
            ("aggregate", lambda: flow.verify(review)),
            ("tests", lambda: flow.verify(review, 2)),
            ("integration", lambda: flow.check(review)),
        ):
            with suppress(Refusal):
                action()
                accepted.append(name)
        self.assertEqual(accepted, [])
        self.assertFalse(flow.ledger.status("job")["complete"])
        self.assertEqual(flow.reports(), [])

    def test_missing_observation_cannot_turn_reject_into_pass(self):
        review = self.pin_with_observation()
        self.incomplete(review, **REJECTION)
        self.assert_no_approval(review, observed=REVIEWER)

    def test_new_delivery_id_cannot_replace_an_unobserved_rejection(self):
        review = self.pin_with_observation()
        self.incomplete(review, **REJECTION)
        self.assert_no_approval(review, message_id="another", observed=REVIEWER)

    def conflicting_rejection(self, **changes):
        flow = self.flow
        review = self.pin_with_observation()
        flow.deliver(review, observed=REVIEWER)
        flow.verify(review)
        flow.verify(review, 2)
        self.assertTrue(flow.check(review)["matched"])
        self.incomplete(review, **REJECTION, **changes)
        with self.assertRaises(Refusal):
            flow.check(review)
        self.assertEqual(flow.reports(), [])

    def test_unobserved_reject_blocks_previous_pass(self):
        self.conflicting_rejection()

    def test_unobserved_reject_under_new_delivery_id_blocks_previous_pass(self):
        self.conflicting_rejection(message_id="another")

    def test_supplement_cannot_change_findings(self):
        review = self.pin_with_observation()
        self.incomplete(review, **REJECTION)
        changed = [dict(FINDING, reproduction_ref="other-input")]
        with self.assertRaises(Refusal):
            self.flow.deliver(review, observed=REVIEWER, **dict(REJECTION, findings=changed))

    def test_supplement_cannot_change_evidence(self):
        review = self.pin_with_observation()
        self.incomplete(review, observed={"vendor": REVIEWER["vendor"]})
        self.assert_no_approval(review, observed=REVIEWER, evidence_ref="changed")

    def test_supplement_cannot_change_snapshot(self):
        review = self.pin_with_observation()
        self.incomplete(review)
        with self.assertRaises(Refusal):
            self.flow.deliver(review, dict(SNAPSHOT, spec_ref="new"), observed=REVIEWER)

    def test_matching_partial_rejection_can_be_completed_after_restart(self):
        review = self.pin_with_observation()
        self.incomplete(review, observed={"model": REVIEWER["model"]}, **REJECTION)
        held, = self.flow.ledger.review_history("job")
        self.assertEqual(held["profile"]["observed"]["model"], REVIEWER["model"])
        missing = {k: REVIEWER[k] for k in ("vendor", "effort")}
        self.flow.deliver(review, message_id="supplement", observed=missing, **REJECTION)
        record, = self.flow.ledger.review_history("job")
        self.assertEqual(record["state"], "reject")
        self.assertEqual(record["findings"], [FINDING])
        self.assertEqual(record["profile"]["observed"], REVIEWER)
        self.assertEqual(record["profile"]["observed"], REVIEWER)

    def test_unobserved_delivery_cannot_reuse_request_message_id(self):
        review = self.pin_with_observation()
        self.incomplete(review, message_id="req", **REJECTION)
        self.assert_no_approval(review, message_id="other", observed=REVIEWER)

    def test_pending_review_reserves_its_id_against_ordinary_messages(self):
        flow = self.flow
        review = self.pin_with_observation()
        self.incomplete(review, message_id="reserved")
        progress = dict(flow.dispatches["s1"], kind="progress", sender="s1", recipient="h",
                        message_id="reserved", reply_to="msg1", payload={"evidence_ref": "late"})
        with self.assertRaises(Refusal):
            flow.ledger.receive(progress, dict(source("s1"), generation=2))

    def test_old_handle_does_not_remove_new_reviewer(self):
        flow = self.flow
        flow.prepare()
        old = flow.ledger
        flow.case.registry = deepcopy(flow.case.registry)
        members = flow.case.registry["projects"]["A"]["members"]
        members["r2"] = dict(members["r"], session="A-r2")
        flow.ledger = flow.case.open()
        review = flow.pin(reviewer_id="r2")
        with suppress(Refusal):
            old.status("job")
        record, = flow.ledger.review_history("job")
        self.assertEqual(record["state"], "pending")
        flow.deliver(review, sender=source("r2"))
        self.assertEqual(flow.ledger.review_history("job")[0]["state"], "pass")

    def changed_revision(self, field, *, failed_pin=False):
        flow = self.flow
        flow.prepare()
        review = flow.pin()
        old_registry = flow.case.registry
        flow.case.registry = deepcopy(old_registry)
        flow.case.registry["projects"]["A"]["task"][field] = "c" * 40
        current = flow.case.open()
        if failed_pin:
            with self.assertRaises(Refusal):
                current.pin_review("job", SNAPSHOT | {field: "c" * 40}, reviewer_id="r",
                                   additional_cost=0, previous_id="wrong", fix_ref="changed")
        else:
            current.review_history("job")
        with self.subTest(path="old handle"):
            # A stale handle may be denied even read access.
            with suppress(Refusal):
                self.assert_no_approval(review)
        with self.subTest(path="old registration"), self.assertRaises(Refusal):
            Ledger(old_registry, source("h"), clock=current.clock)
        record, = current.review_history("job")
        self.assertEqual(record["state"], "invalidated")
        self.assertFalse(current.status("job")["complete"])
        self.assertNotIn("report", [m["kind"] for m in current.outbox()])

    def test_target_change_seen_only_by_history(self):
        self.changed_revision("target_sha")

    def test_base_change_seen_only_by_history(self):
        self.changed_revision("base_sha")

    def test_failed_repin_does_not_restore_old_target(self):
        self.changed_revision("target_sha", failed_pin=True)

    def test_failed_repin_does_not_restore_old_base(self):
        self.changed_revision("base_sha", failed_pin=True)

    def revoked_report(self, *, remove=False):
        flow = self.flow
        flow.complete()
        report, = flow.reports()
        if remove:
            flow.case.members.pop("p")
        else:
            partner = flow.case.members["p"]
            partner["generation"] = 2
            partner["grants"].pop("read_report")
        flow.ledger = flow.case.open()
        with self.subTest(path="outbox"):
            self.assertNotIn(report, flow.reports())
        with self.subTest(path="mark_sent"), self.assertRaises(Refusal):
            flow.ledger.mark_sent(report)

    def test_report_grant_revoked_before_delivery(self):
        self.revoked_report()

    def test_recipient_removed_before_delivery(self):
        self.revoked_report(remove=True)

    def test_pass_cannot_carry_findings(self):
        self.flow.prepare()
        review = self.flow.pin()
        self.assert_no_approval(review, findings=[FINDING])

    def reviewer_cost(self, *costs):
        self.flow.case.capabilities["r"] = [
            dict(capability(REVIEWER), model=f"critic{i}", additional_cost=cost)
            for i, cost in enumerate(costs)
        ]
        self.flow.prepare()

    def test_session_only_review_checks_cost_without_a_model_rule(self):
        self.reviewer_cost(1)
        with self.assertRaises(Refusal):
            self.flow.pin()

    def test_session_only_review_requires_known_cost(self):
        self.reviewer_cost(None)
        with self.assertRaises(Refusal):
            self.flow.pin()

    def test_session_only_review_cannot_ignore_paid_option(self):
        self.reviewer_cost(0, 1)
        with self.assertRaises(Refusal):
            self.flow.pin()

    def test_session_only_zero_cost_candidates_are_allowed(self):
        self.reviewer_cost(0, 0)
        self.flow.deliver(self.flow.pin())
        self.assertEqual(self.flow.ledger.review_history("job")[0]["state"], "pass")

    def test_hub_must_retain_assign_authority_to_pin(self):
        flow = self.flow
        flow.prepare()
        hub = flow.case.members["h"]
        hub["generation"] = 2
        hub["grants"].pop("assign")
        current = dict(source("h"), generation=2)
        flow.ledger = Ledger(flow.case.registry, current, clock=flow.ledger.clock)
        with self.assertRaises(Refusal):
            flow.pin()
