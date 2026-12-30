"""Synthetic M02-08 flows. The ledger clock advances only when a test says so."""

import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
from threading import Barrier

import test_ledger
import test_parallel
import test_review
from test_ledger import CHECKS, source
from thinkrelay import Ledger
from thinkrelay.validation import Refusal


def replace_hub(registry, name="next", generation=2, *, assign=True):
    updated = deepcopy(registry)
    members = updated["projects"]["A"]["members"]
    member = members.pop("h")
    if not assign:
        member["grants"].pop("assign")
    members[name] = dict(member, session=f"A-{name}", generation=generation)
    return updated, dict(source(name), generation=generation)


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.case = test_ledger.LedgerTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.start_time = self.case.now
        self.ledger = self.case.ledger

    def at(self, seconds):
        self.case.now = self.start_time + timedelta(seconds=seconds)

    def progress(self):
        return self.ledger.progress("job")

    def task(self):
        return self.progress()["tasks"][0]

    def handoff(self, **options):
        registry, hub = replace_hub(self.case.registry, **options)
        self.ledger = Ledger(registry, hub, clock=lambda: self.case.now)
        return hub

    def test_boundaries_duplicate_dispatch_and_hub_change(self):
        self.case.assigned()
        self.at(59.999999)
        self.assertFalse(self.task()["investigating"])
        resent = dict(self.case.dispatch, message_id="again", sent_at="2026-01-01T00:00:59Z")
        self.assertTrue(self.ledger.receive(resent, source("h"))["duplicate"])
        self.at(60)
        first = self.task()
        self.assertTrue(first["investigating"])
        self.assertEqual(first["first_sent_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(first["reconcile_started_at"], "2026-01-01T00:01:00Z")
        self.assertEqual(self.progress()["exceptions"], [
            dict(task_id="build", dispatch_id="d1", reason="ack_timeout", decision_to="hub",
                 evidence_ref="msg1")])
        self.at(659.999999)
        current = self.handoff()
        self.assertFalse(self.task()["escalated"])
        self.assertTrue(self.ledger.receive(dict(resent, sender="next"), current)["duplicate"])
        new_request = dict(self.case.request, recipient="next", message_id="new-request")
        self.assertTrue(self.ledger.receive(new_request, source("p"))["duplicate"])
        self.at(660)
        self.assertTrue(self.task()["escalated"])
        self.assertEqual(self.task()["state"], "assigned")
        self.assertEqual(self.progress()["exceptions"][0]["decision_to"], "thinking_partner")
        self.assertFalse(self.case.launches)
        with self.assertRaises(Refusal):
            self.ledger.receive(self.case.reply("ack"), source("s"))
        self.assertIsNone(self.task()["ack_at"])
        ack = dict(self.case.reply("ack"), recipient="next")
        self.ledger.receive(ack, source("s"))
        self.at(720)
        self.ledger.receive(dict(ack, message_id="ack-copy"), source("s"))
        resumed = self.task()
        self.assertEqual(resumed["ack_at"], "2026-01-01T00:11:00Z")
        self.assertEqual(resumed["reconcile_started_at"], first["reconcile_started_at"])
        self.assertFalse(resumed["investigating"] or resumed["escalated"])
        self.assertEqual(self.progress()["exceptions"], [])

    def test_reopen_after_both_deadlines(self):
        self.case.assigned()
        self.at(660)
        self.ledger = self.case.open()
        self.assertTrue(self.task()["escalated"])
        self.assertEqual(self.task()["reconcile_started_at"], "2026-01-01T00:01:00Z")
        self.at(500)  # A clock correction cannot undo a persisted escalation.
        self.assertTrue(self.case.open().progress("job")["tasks"][0]["escalated"])

    def test_reassignment_does_not_restart_attempt_clock(self):
        self.case.assigned()
        self.at(120)
        self.assertTrue(self.task()["investigating"])
        self.case.project["members"]["s"]["generation"] = 3
        self.case.project["task"]["generation"] = 3
        self.ledger = self.case.open()
        updated = dict(self.case.dispatch, dispatch_id="d2", message_id="second", owner_generation=3,
                       sent_at="2026-01-01T00:02:00Z")
        self.ledger.receive(updated, source("h"))
        self.at(660)
        self.assertTrue(self.task()["escalated"])
        self.assertEqual(self.task()["first_sent_at"], "2026-01-01T00:00:00Z")
        with self.assertRaises(Refusal):
            self.ledger.receive(self.case.reply("ack"), source("s"))

    def test_confirmed_execution_waits_for_its_deadline(self):
        self.case.assigned()
        self.case.start()
        self.at(660)
        self.assertFalse(self.task()["investigating"])
        self.at(3600)
        self.assertEqual(self.progress()["exceptions"][0]["reason"], "deadline_exceeded")
        self.at(4200)
        self.assertTrue(self.task()["escalated"])
        self.assertEqual(self.task()["state"], "running")
        self.case.send(self.case.result())
        self.assertFalse(self.task()["investigating"])

    def test_new_hub_competes_only_once_on_the_existing_assignment(self):
        self.case.assigned()
        self.handoff()
        with self.assertRaises(Refusal):
            self.case.start()
        gate = Barrier(2, timeout=10)

        def start():
            current = Ledger(self.ledger.registry, self.ledger.hub, clock=lambda: self.case.now)
            gate.wait()
            try:
                current.start("d1", self.case.launch, cost=0)
                return True
            except Refusal:
                return False

        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(start) for _ in range(2)]
            self.assertEqual(sum(f.result() for f in futures), 1)
        self.assertEqual(self.case.launches, ["d1"])
        self.ledger.receive(dict(self.case.result(), recipient="next"), source("s"))
        self.assertTrue(self.ledger.verify("d1", **CHECKS)["complete"])

    def test_old_hub_result_is_evidence_until_confirmed(self):
        self.case.assigned()
        self.case.start()
        self.at(12)
        self.case.ledger.recover()
        self.at(611.999999)
        self.handoff()
        self.assertFalse(self.task()["escalated"])
        self.at(612)
        self.assertTrue(self.task()["escalated"])
        result = self.case.result()
        for route, evidence in ((dict(source("s"), session="forged"), None), (source("s"), "finished")):
            with self.assertRaises(Refusal):
                self.ledger.receive(result, route)
            self.assertEqual(self.ledger.events("job")[-1]["evidence_ref"], evidence)
        self.assertEqual(self.task()["state"], "unknown")
        with self.assertRaises(Refusal):
            self.ledger.start("d1", self.case.launch, cost=0)
        self.ledger.reconcile("d1", "running", "run-d1")
        self.assertEqual(self.progress()["exceptions"], [])
        with self.assertRaises(Refusal):
            self.ledger.reconcile("d1", "reported", "finished", result=dict(result, recipient="unknown"))
        self.ledger.reconcile("d1", "reported", "finished", result=result)
        self.assertTrue(self.ledger.verify("d1", **CHECKS)["complete"])
        self.assertEqual(self.case.launches, ["d1"])

    def test_cost_and_revoked_rights_go_directly_to_user(self):
        self.case.assigned()
        with self.assertRaises(Refusal):
            self.case.start(cost=None)
        self.assertEqual(self.progress()["exceptions"][0]["decision_to"], "user")
        self.handoff(assign=False)
        with self.assertRaises(Refusal):
            self.ledger.start("d1", self.case.launch, cost=0)
        self.assertEqual(self.progress()["exceptions"][0]["reason"], "not_granted")
        self.assertEqual(self.progress()["exceptions"][0]["decision_to"], "user")
        self.assertEqual(self.case.launches, [])

    def test_unknown_blocks_only_its_dependents(self):
        self.case.request["payload"]["task_ids"].extend(["dependent", "independent"])
        self.case.assigned()
        for task, depends in (("dependent", ["build"]), ("independent", [])):
            self.case.send(dict(self.case.dispatch, dispatch_id="d-" + task, task_id=task, message_id=task,
                                payload=dict(self.case.dispatch["payload"], depends_on=depends)))
        self.case.start()
        self.ledger.recover()
        with self.assertRaises(Refusal):
            self.case.start("d-dependent")
        self.case.start("d-independent")
        self.case.send(dict(self.case.result(), task_id="independent", dispatch_id="d-independent",
                            message_id="done", reply_to="independent",
                            payload=dict(self.case.result()["payload"], run_id="run-d-independent")))
        self.ledger.verify("d-independent", **CHECKS)
        status = self.progress()
        self.assertEqual([t["state"] for t in status["tasks"]], ["unknown", "held", "verified"])
        self.assertEqual(status["tasks"][1]["blocked_by"], ["build"])
        self.assertEqual({e["reason"] for e in status["exceptions"]},
                         {"execution_unknown", "dependencies_pending"})
        self.assertEqual(status["uncollected"], ["build", "dependent"])
        self.ledger.reconcile("d1", "running", "run-d1")
        self.case.send(self.case.result())
        self.ledger.verify("d1", **CHECKS)
        self.case.start("d-dependent")
        self.assertEqual(self.case.launches, ["d1", "d-independent", "d-dependent"])

    def test_missing_artifact_differs_from_an_unreadable_ledger(self):
        self.case.assigned()
        self.case.start()
        self.case.send(self.case.result(artifact=None))
        status = self.progress()
        self.assertEqual(status["uncollected"], ["build"])
        self.assertEqual(status["exceptions"][0]["reason"], "missing_artifact")
        self.case.send(dict(self.case.result(), message_id="supplement"))
        self.assertEqual(self.progress()["uncollected"], [])
        with closing(sqlite3.connect(self.ledger.path)) as db, db:
            db.execute("UPDATE dispatches SET request_id='wrong'")
        with self.assertRaises(Refusal):
            self.progress()


class ParallelProgressTests(unittest.TestCase):
    def test_inherited_parallel_dispatches_and_single_final_report(self):
        case = test_parallel.ParallelTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.assign()
        registry, hub = replace_hub(case.registry)
        ledger = Ledger(registry, hub, clock=case.ledger.clock)
        case.ledger = ledger
        self.assertEqual(case.run_both()["state"], "reported")
        case.verify(1)
        self.assertFalse(ledger.progress("job")["complete"])
        self.assertFalse(any(m["kind"] == "report" for m in ledger.outbox()))
        case.verify(2)
        self.assertCountEqual(case.calls, [("s1", "d1"), ("s2", "d2")])
        for current in (ledger, Ledger(registry, hub, clock=ledger.clock)):
            self.assertTrue(current.progress("job")["complete"])
            report, = [m for m in current.outbox() if m["kind"] == "report"]
            self.assertEqual(report["sender"], "next")
            self.assertEqual(report["payload"]["exceptions"], [])
            self.assertEqual([t["tests_ref"] for t in report["payload"]["tasks"]], ["checks", "checks"])
        ledger.mark_sent(report["message_id"])
        self.assertFalse(any(m["kind"] == "report" for m in ledger.outbox()))

    def test_pinned_report_contains_integrated_and_individual_evidence(self):
        flow = test_review.ReviewTests()
        self.addCleanup(flow.doCleanups)
        flow.setUp()
        key = flow.complete()
        report, = [m["payload"] for m in flow.ledger.outbox() if m["kind"] == "report"]
        self.assertEqual((report["review_id"], report["verdict"]), (key, "pass"))
        self.assertEqual(report["review_evidence_ref"], "assessment")
        self.assertEqual(report["snapshot"], test_review.SNAPSHOT)
        for task in report["tasks"]:
            self.assertEqual(task["review_ref"], key)
            self.assertEqual(task["tests_ref"], test_review.SNAPSHOT["evidence_ref"])
            self.assertTrue(task["artifact_ref"] and task["evidence_ref"])


class ReviewIssueTests(unittest.TestCase):
    def setUp(self):
        self.flow = test_review.ReviewTests()
        self.addCleanup(self.flow.doCleanups)
        self.flow.setUp()

    def issues(self):
        return self.flow.ledger.progress("job")["exceptions"]

    def assert_blocked(self, reason, evidence, **options):
        flow = self.flow
        with self.assertRaises(Refusal) as refused:
            flow.pin(**options)
        self.assertEqual(refused.exception.args[0], reason)
        expected = [dict(task_id=None, dispatch_id=None, reason=reason, evidence_ref=evidence,
                         decision_to="user")]
        self.assertEqual(self.issues(), expected)
        flow.ledger = Ledger(flow.ledger.registry, flow.ledger.hub, clock=flow.ledger.clock)
        self.assertEqual(self.issues(), expected)

    def finish(self, **options):
        flow = self.flow
        key = flow.pin()
        self.assertEqual([e["reason"] for e in self.issues()], ["review_pending"])
        flow.deliver(key, **options)
        flow.verify(key)
        self.assertTrue(flow.verify(key, 2)["complete"])
        self.assertEqual(self.issues(), [])
        report, = [m for m in flow.ledger.outbox() if m["kind"] == "report"]
        self.assertEqual(report["payload"]["exceptions"], [])

    def test_registered_cost_overrides_claim_until_corrected_and_pinned(self):
        flow = self.flow
        flow.configure_reviewer(test_review.REVIEWER)
        capability = flow.case.capabilities["r"][0]
        capability["additional_cost"] = 1
        flow.prepare()
        for _ in range(2):
            self.assert_blocked("cost_unverified", "registry.projects.A.parallel.capabilities.r")
        self.assertEqual(flow.ledger.review_history("job"), [])
        capability["additional_cost"] = 0
        self.finish(observed=test_review.REVIEWER)

    def test_new_hub_needs_assign_even_when_it_has_update(self):
        flow = self.flow
        flow.prepare()
        registry, hub = replace_hub(flow.case.registry, assign=False)
        flow.ledger = Ledger(registry, hub, clock=flow.ledger.clock)
        self.assert_blocked("not_granted", "registry.projects.A.members.next.grants.assign")
        registry, hub = replace_hub(flow.case.registry, generation=3)
        flow.ledger = Ledger(registry, hub, clock=flow.ledger.clock)
        self.finish()

    def test_reviewer_both_grants_and_scope_are_checked_again(self):
        flow = self.flow
        flow.reviewer["grants"].pop("inspect")
        flow.prepare()
        self.assert_blocked("not_granted", "registry.projects.A.members.r.grants.inspect")
        flow.reviewer.update(generation=2, grants={"inspect": "work"})
        self.assert_blocked("not_granted", "registry.projects.A.members.r.grants.review")
        flow.reviewer.update(generation=3, grants={"inspect": "src", "review": "inbox"})
        self.assert_blocked("outside_grant", "registry.projects.A.members.r.grants.inspect")
        flow.reviewer.update(generation=4, grants={"inspect": "work", "review": "inbox"})
        self.finish(sender=dict(source("r"), generation=4))

    def test_optional_pin_refusal_does_not_block_verified_report(self):
        flow = self.flow
        flow.prepare(required=False)
        self.assert_blocked("cost_unverified", "additional_cost", additional_cost=None)
        flow.verify(None)
        self.assertTrue(flow.verify(None, 2)["complete"])
        self.assertEqual(self.issues(), [])
        self.assertEqual(len(flow.reports()), 1)

    def test_extra_pin_refusals_do_not_block_current_verdict(self):
        flow = self.flow
        flow.prepare()
        key = flow.pin()
        for expected in (["review_pending"], []):
            with self.assertRaises(Refusal):
                flow.pin(additional_cost=1)
            self.assertEqual([e["reason"] for e in self.issues()], expected)
            flow.deliver(key)
        flow.verify(key)
        self.assertTrue(flow.verify(key, 2)["complete"])
        self.assertEqual(len(flow.reports()), 1)

    def test_changed_snapshot_without_budget_invalidates_and_alerts(self):
        flow = self.flow
        key = flow.complete()
        changed = dict(test_review.SNAPSHOT, conditions_ref="new-checks")
        self.assert_blocked("cost_unverified", "additional_cost", snapshot=changed,
                            additional_cost=1, previous_id=key, fix_ref="changed")
        self.assertEqual(flow.reports(), [])
        flow.pin(changed, previous_id=key, fix_ref="changed")
        self.assertEqual([e["reason"] for e in self.issues()], ["review_pending"])
