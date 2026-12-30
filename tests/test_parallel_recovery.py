"""Parallel handoff, evidence recovery, and workspace reservations."""

import sqlite3
import unittest
from contextlib import closing

import test_parallel as fixtures
from thinkrelay.validation import Refusal


class ParallelRecoveryTests(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.ParallelTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.assign()
        self.ledger = case.ledger
        following = dict(case.request, request_id="next", message_id="req2")
        self.ledger.receive(following, fixtures.source("p"))
        following_dispatch = dict(case.dispatches["s1"], request_id="next", reply_to="req2",
                                  dispatch_id="d3", message_id="msg3")
        self.ledger.receive(following_dispatch, fixtures.source("h"))

    def launch(self, did="d1"):
        status = self.ledger.run_parallel([did], self.case.workers)
        return fixtures.tasks(status)["aggregate"]

    def assert_busy(self):
        self.assertEqual(self.launch("d3")["hold_reason"], "worker_busy")
        self.assertEqual(self.case.calls, [("s1", "d1")])

    def test_withdrawal_after_claim_cancels_before_handoff(self):
        def withdraw(stage):
            if stage == "after_claim":
                self.case.open().withdraw("job")

        self.ledger.checkpoint = withdraw
        task = self.launch()
        self.assertEqual(task["state"], "cancelled")
        self.assertEqual(task["hold_reason"], "withdrawn")
        self.assertIsNone(task["run_id"])
        self.assertTrue(task["launch_id"])
        self.ledger = self.case.open()
        events = [e for e in self.ledger.events("job") if e["action"] == "cancelled"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["evidence_ref"], task["launch_id"])
        self.assertEqual(events[0]["reason"], "withdrawn")
        self.assertEqual(self.ledger.recover(), [])
        self.assertEqual(self.launch("d3")["state"], "reported")
        self.assertEqual(self.case.calls, [("s1", "d3")])

    def test_changed_cost_cancels_without_reusing_claim(self):
        cap = self.case.capabilities["s1"][0]

        def change_cost(stage):
            if stage == "after_claim":
                cap["additional_cost"] = 1

        self.ledger.checkpoint = change_cost
        task = self.launch()
        self.assertEqual(task["state"], "cancelled")
        self.assertEqual(task["hold_reason"], "cost_unverified")
        self.ledger = self.case.open()
        cap["additional_cost"] = 0
        self.assertEqual(self.launch()["state"], "cancelled")
        with self.assertRaises(Refusal):
            self.ledger.recover_profile("d1", run_id=task["launch_id"], observed=fixtures.CODE,
                                        evidence_ref="false-receipt")
        self.assertEqual(self.launch("d3")["state"], "reported")
        self.assertEqual(self.case.calls, [("s1", "d3")])

    def test_interruption_recovers_only_original_invocation(self):
        receipts = []

        def worker(dispatch, selected, directory):
            receipts.append(dispatch["run_id"])
            return self.case.worker("s1")(dispatch, selected, directory)

        def interrupt(stage):
            if stage == "after_launch":
                raise RuntimeError("interrupted")

        self.ledger.checkpoint = interrupt
        self.case.workers["s1"] = worker
        with self.assertRaises(RuntimeError):
            self.launch()
        self.ledger = self.case.open()
        self.assertEqual(self.ledger.recover(), ["d1"])
        pending = self.launch()
        self.assertEqual(pending["state"], "unknown")
        self.assertEqual(receipts, [pending["launch_id"]])
        self.assertIsNone(pending["run_id"])
        self.assertNotIn("run_id", self.case.dispatches["s1"])
        self.assert_busy()
        proof = dict(run_id=receipts[0], observed=fixtures.CODE, evidence_ref="receipt")
        for change in (dict(run_id="different"), dict(observed=None), dict(evidence_ref=None),
                       dict(evidence_ref=receipts[0]), dict(observed={"model": "code"})):
            with self.subTest(change=change), self.assertRaises(Refusal):
                self.ledger.recover_profile("d1", **(proof | change))
        with self.assertRaises(Refusal):
            self.ledger.reconcile("d1", "running", receipts[0])
        status = self.ledger.recover_profile("d1", **proof)
        recovered = fixtures.tasks(status)["aggregate"]
        self.assertEqual(recovered["state"], "running")
        self.assertEqual(recovered["run_id"], receipts[0])
        self.assertEqual(recovered["profile"]["observation_evidence_ref"], "receipt")
        self.assert_busy()
        self.ledger.reconcile("d1", "failed", "failure-confirmed")
        self.assertEqual(self.launch("d3")["state"], "reported")
        self.assertEqual(self.case.calls, [("s1", "d1"), ("s1", "d3")])

    def test_late_observation_fills_missing_fields_and_preserves_proof(self):
        self.case.workers["s1"] = self.case.worker("s1", observed={"model": "code"})
        task = self.launch()
        self.assertEqual(task["profile"]["observation_status"], "unverified")
        proof = dict(run_id=task["run_id"], observed=fixtures.CODE, evidence_ref="adapter")
        self.ledger.recover_profile("d1", **proof)
        self.assertEqual(self.ledger.recover(), ["d1"])
        with self.assertRaises(Refusal):
            self.ledger.recover_profile("d1", **dict(proof, evidence_ref="replacement"))
        profile = self.case.open().profile("d1")
        self.assertEqual(profile["observed"], fixtures.CODE)
        self.assertEqual(profile["observation_evidence_ref"], "adapter")
        self.assertEqual(self.ledger.recover_profile("d1", **proof)["tasks"][0]["state"], "running")

    def test_receipt_must_match_the_durable_claim(self):
        self.case.workers["s1"] = self.case.worker("s1", observed=None)
        self.assertEqual(self.launch()["state"], "unknown")
        with closing(sqlite3.connect(self.ledger.path)) as db, db:
            db.execute("UPDATE tasks SET launch_id='other', run_id='other' WHERE dispatch_id='d1'")
        with self.assertRaises(Refusal):
            self.ledger.recover_profile("d1", run_id="other", observed=fixtures.CODE,
                                        evidence_ref="unrelated")
        self.assert_busy()

    def test_known_mismatch_cannot_be_overwritten(self):
        self.case.workers["s1"] = self.case.worker("s1", observed=fixtures.TEST)
        task = self.launch()
        self.assertEqual(task["profile"]["observation_status"], "mismatch")
        with self.assertRaises(Refusal):
            self.ledger.recover_profile("d1", run_id=task["run_id"], observed=fixtures.CODE,
                                        evidence_ref="replacement")
        self.assertEqual(self.case.open().profile("d1")["observed"], fixtures.TEST)
        self.assert_busy()

    def test_late_conflict_cannot_be_erased_by_another_receipt(self):
        self.case.workers["s1"] = self.case.worker("s1", observed={"model": "code"})
        task = self.launch()
        for observed in (fixtures.TEST, fixtures.CODE):
            with self.assertRaises(Refusal):
                self.ledger.recover_profile("d1", run_id=task["run_id"], observed=observed,
                                            evidence_ref="receipt")
        profile = self.case.open().profile("d1")
        self.assertEqual(profile["observed"]["model"], "code")
        self.assertEqual(profile["observation_status"], "mismatch")
        self.assertEqual(profile["conflicting_observation"], fixtures.TEST)
        with self.assertRaises(Refusal):
            self.ledger.reconcile("d1", "failed", "attempted-bypass")
        self.assert_busy()

    def test_reported_artifact_reserves_scope_until_verified(self):
        self.assertEqual(self.launch()["state"], "reported")
        self.assert_busy()
        self.case.verify(1)
        self.assertEqual(self.launch("d3")["state"], "reported")
        self.assertEqual(self.case.calls, [("s1", "d1"), ("s1", "d3")])

    def test_missing_artifact_reserves_scope_even_after_withdrawal(self):
        self.case.workers["s1"] = self.case.worker("s1", artifact_ref=None)
        self.assertEqual(self.launch()["state"], "reported")
        self.assert_busy()
        self.ledger.withdraw("job")
        self.ledger = self.case.open()
        self.assert_busy()
