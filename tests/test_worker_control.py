"""Integration tests for the hand-operated Hub. No native tools are invoked."""

from concurrent.futures import ThreadPoolExecutor
import unittest

import test_manual
from thinkrelay import direct_commands, mailbox, manual, manual_approval
from thinkrelay.validation import Hold


class WorkerControl(unittest.TestCase):
    def setUp(self):
        fixture = test_manual.ManualSessions()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.fixture = fixture
        fixture.pair(tp_approval=True)
        self.root = fixture.root
        self.hub = fixture.hub
        self.tp = manual.partner_binding(self.root, fixture.tp)
        fixture.approved_job("one")
        self.hub("take", "one")
        self.assertTrue(self.hub("ack", "one")["owner_approval"]["delegate_once"])

    def worker(self, role, state, task=None):
        ids = () if task is None else (task,)
        result = self.hub("worker", "one", role, state, *ids)
        for field in ("delegate_once", "launch_authorized", "send_authorized", "resume_authorized"):
            self.assertFalse(result[field])
        return result["action"]

    def tp_command(self, action, workers=None):
        return direct_commands.tp_update(self.root, self.tp, action, request_id="one", workers=workers)

    def test_two_previously_finished_spokes_do_not_receive_another_stop(self):
        members = (("implementation", "worker-a"), ("test", "worker-b"))
        for role, task in members:
            self.worker(role, "started", task)
            self.worker(role, "ended", task)
        self.hub("stop", "one")
        for role, task in members:
            self.assertEqual(self.worker(role, "ended", task), "skip_ended")
            self.assertEqual(self.worker(role, "running", task), "skip_ended")
        status = self.hub("status")
        for _, task in members:
            self.assertNotIn(task, str(status))
        self.hub("stopped", "one", "ended")
        self.tp_command("receive-stop")
        self.assertEqual(self.tp_command("confirm-stop", "ended")["status"], "stop_confirmed")
        with self.assertRaises(Hold):
            self.worker("implementation", "running", "worker-a")

    def test_simultaneous_stop_checks_reserve_only_one_action_across_restarts(self):
        self.worker("implementation", "started", "worker-c")
        with self.assertRaises(Hold):
            self.worker("implementation", "running", "worker-c")
        self.hub("stop", "one")
        self.assertEqual(self.worker("test", "not_started"), "skip_unstarted")
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(self.worker, "implementation", "running", "worker-c") for _ in range(2)]
            self.assertCountEqual([job.result(timeout=10) for job in jobs], ["stop_once", "await_exit"])
        self.assertEqual(self.worker("implementation", "absent", "worker-c"), "reconcile_first")
        self.assertEqual(self.worker("implementation", "running", "worker-c"), "await_exit")
        job = self.hub("status")["requests"]["one"]
        self.assertEqual(job["worker_states"]["implementation"], "stop_requested")
        for claim in ("none", "ended"):
            with self.assertRaisesRegex(Hold, "workers_unverified"):
                self.hub("stopped", "one", claim)
        with self.assertRaises(Hold):
            self.worker("implementation", "not_started")
        self.assertEqual(self.worker("implementation", "ended", "worker-c"), "skip_ended")
        self.assertEqual(self.hub("status")["requests"]["one"]["worker_states"],
                         {"implementation": "ended", "test": "not_started"})
        self.hub("stopped", "one", "ended")
        self.tp_command("receive-stop")
        self.tp_command("confirm-stop", "ended")

    def test_stop_before_delivery_never_grants_workers(self):
        manual.exchange(self.root, self.tp, "request", "early", text="unclaimed")
        self.hub("stop", "early")
        with self.assertRaisesRegex(Hold, "worker_report_unavailable"):
            self.hub("worker", "early", "test", "started", "late")
        self.hub("stopped", "early", "none")
        self.assertNotIn("worker_states", self.hub("status")["requests"]["early"])

    def test_missing_unknown_and_absent_are_not_proof_of_exit(self):
        self.worker("test", "started", "worker-d")
        self.hub("stop", "one")
        self.tp_command("receive-stop")
        for state in ("absent", "unknown"):
            self.assertEqual(self.worker("test", state, "worker-d"), "reconcile_first")
            for report in ("none", "ended"):
                with self.assertRaises(Hold):
                    self.hub("stopped", "one", report)
                with self.assertRaises(Hold):
                    self.tp_command("confirm-stop", report)
        self.worker("test", "ended", "worker-d")
        with self.assertRaises(Hold):
            self.hub("stopped", "one", "ended")
        self.worker("implementation", "not_started")
        self.hub("stopped", "one", "ended")
        self.tp_command("confirm-stop", "ended")

    def test_wrong_role_swapped_identity_and_unbound_worker_are_refused(self):
        self.worker("implementation", "started", "worker-e")
        for role, task in (("other", "worker-f"), ("test", "worker-e"),
                           ("implementation", "worker-f"), ("test", "unsafe/ID")):
            with self.assertRaises(Hold):
                self.worker(role, "started", task)
        with self.assertRaises(Hold):
            mailbox.execute(self.root, "worker", dict(self.tp, request_id="one",
                            slot="implementation", observation="ended", task_id="worker-e"))
        self.hub("stop", "one")
        for role, task in (("implementation", "worker-f"), ("test", "worker-e"), ("test", "worker-f")):
            for obs in ("running", "ended"):
                with self.assertRaises(Hold):
                    self.worker(role, obs, task)
        self.assertEqual(self.worker("implementation", "running", "worker-e"), "stop_once")

    def test_no_launch_needs_explicit_evidence_for_both_roles(self):
        self.hub("stop", "one")
        with self.assertRaises(Hold):
            self.hub("stopped", "one", "none")
        for role in ("test", "implementation"):
            self.assertEqual(self.worker(role, "not_started"), "skip_unstarted")
        with self.assertRaises(Hold):
            self.hub("stopped", "one", "ended")
        self.hub("stopped", "one", "none")
        self.tp_command("receive-stop")
        self.tp_command("confirm-stop", "none")

    def test_tracking_requires_first_approved_delivery_and_no_second_grant(self):
        self.assertNotIn("owner_approval", self.hub("ack", "one"))
        self.assertEqual(self.hub("status")["requests"]["one"]["worker_states"], {})
        manual.exchange(self.root, self.tp, "request", "plain", text="not approved")
        self.hub("take", "plain")
        self.hub("ack", "plain")
        with self.assertRaisesRegex(Hold, "worker_report_unavailable"):
            self.hub("worker", "plain", "implementation", "started", "plain-job")
        self.assertNotIn("worker_states", self.hub("status")["requests"]["plain"])

    def test_completed_task_id_cannot_be_bound_to_a_new_request(self):
        self.worker("test", "started", "prior-id")
        self.worker("test", "ended", "prior-id")
        self.hub("reply", "one", text="first assignment")
        manual.exchange(self.root, self.tp, "take", "one")
        manual.exchange(self.root, self.tp, "ack", "one")
        second = self.fixture.approved_job("two", send=False)
        with self.fixture.listening():
            with self.assertRaisesRegex(Hold, "decision_used"):
                manual_approval.submit(**second)
            second["decision_id"] = "another-owner-decision"
            manual_approval.submit(**second)
        self.hub("take", "two")
        self.hub("ack", "two")
        with self.assertRaisesRegex(Hold, "duplicate_worker"):
            self.hub("worker", "two", "implementation", "started", "prior-id")
        self.assertEqual(self.hub("status")["requests"]["two"]["worker_states"], {})

    def test_tp_stop_receipt_does_not_reserve_or_repeat_a_worker_stop(self):
        self.worker("implementation", "started", "native")
        manual.exchange(self.root, self.tp, "stop", "one")
        self.assertEqual(self.hub("take", "one")["kind"], "stop")
        self.hub("ack-stop", "one")
        self.assertEqual(self.worker("implementation", "running", "native"), "stop_once")
        self.assertEqual(self.worker("implementation", "running", "native"), "await_exit")
        self.assertEqual(self.worker("implementation", "ended", "native"), "skip_ended")
        self.assertEqual(self.worker("test", "not_started"), "skip_unstarted")
        self.hub("stopped", "one", "ended")
        self.assertEqual(self.tp_command("confirm-stop", "ended")["status"], "stop_confirmed")

    def test_unfinished_worker_rejects_reply_and_late_registration_is_held(self):
        self.worker("test", "started", "open-task")
        with self.assertRaisesRegex(Hold, "workers_unverified"):
            self.hub("reply", "one", text="premature")
        self.hub("stop", "one")
        with self.assertRaises(Hold):
            self.worker("implementation", "started", "late")
        self.assertEqual(self.worker("test", "unknown", "open-task"), "reconcile_first")
        with self.assertRaises(Hold):
            self.hub("stopped", "one", "none")
        self.worker("test", "ended", "open-task")
        self.worker("implementation", "not_started")
        self.hub("stopped", "one", "ended")

    def test_pre_upgrade_journal_can_still_be_reconciled(self):
        from types import SimpleNamespace

        # Version 1 manual sessions had direct instructions but no tracking marker.
        pair = "old"
        log = SimpleNamespace(events=[])
        log.append = log.events.append
        for sender in ("hub", "thinking_partner"):
            log.append(dict(kind="join", pair=pair, sender=sender, direct_version=1))
        log.append(dict(kind="request", sender="thinking_partner", request_id="a", text="demo",
                        pair=pair, tp_decision={"expires_at": 1}))
        for kind in ("take", "ack"):
            log.append(dict(kind=kind, sender="hub", request_id="a", pair=pair))
        args = dict(pair_id=pair, request_id="a", role="hub")
        mailbox._operate(log, pair, "hub", "join", args)
        job = mailbox._operate(log, pair, "hub", "status", args)["requests"]["a"]
        self.assertNotIn("worker_states", job)
        mailbox._operate(log, pair, "hub", "stop", args)
        result = mailbox._operate(log, pair, "hub", "stopped", dict(args, workers="ended"))
        self.assertEqual(result["status"], "stop_requested")

    def confirm_worker(self, slot, task):
        return direct_commands.tp_update(self.root, self.tp, "confirm-worker", request_id="one",
                                         acknowledgement=dict(slot=slot, task_id=task))

    def test_stop_between_launch_and_binding_needs_independent_exit_confirmation(self):
        slot, task = "implementation", "late-task"
        with self.assertRaises(Hold):
            self.worker(slot, "late_ended", task)
        # The actual launch preceded TP's stop, but its binding did not.
        manual.exchange(self.root, self.tp, "stop", "one")
        self.hub("take", "one")
        self.hub("ack-stop", "one")
        for event in ("started", "running", "ended"):
            with self.assertRaises(Hold):
                self.worker(slot, event, task)
        self.worker("test", "not_started")
        self.assertEqual(self.worker(slot, "late_ended", task), "await_tp")
        updates = direct_commands.tp_update(self.root, self.tp, "updates")
        self.assertEqual(updates["update_pending"], ["one"])
        self.assertNotIn(task, str(updates))
        for event in ("started", "running", "ended", "confirm_ended"):
            with self.assertRaises(Hold):
                self.worker(slot, event, task)
        for role, value in (("test", task), (slot, "wrong-id"), (slot, None)):
            with self.assertRaises(Hold):
                self.confirm_worker(role, value)
        with self.assertRaisesRegex(Hold, "workers_unverified"):
            self.hub("stopped", "one", "ended")
        check = self.confirm_worker(slot, task)
        self.assertEqual(check["status"], "stop_received")
        self.assertFalse(any(check[k] for k in ("launch_authorized", "send_authorized",
                                               "resume_authorized", "delegate_once")))
        self.assertNotIn(task, str(check))
        self.assertEqual(self.confirm_worker(slot, task)["action"], "confirmed_ended")
        self.assertEqual(self.worker(slot, "running", task), "skip_ended")
        with self.assertRaises(Hold):
            self.tp_command("confirm-stop", "ended")
        self.hub("stopped", "one", "ended")
        self.assertEqual(self.tp_command("confirm-stop", "ended")["status"], "stop_confirmed")

    def test_late_evidence_cannot_replace_a_binding_or_skip_stop_receipt(self):
        self.worker("implementation", "started", "bound")
        self.hub("stop", "one")
        with self.assertRaises(Hold):
            self.worker("implementation", "late_ended", "bound")
        with self.assertRaises(Hold):
            self.worker("test", "late_ended", "bound")
        self.worker("test", "late_ended", "late-test")
        with self.assertRaises(Hold):
            self.confirm_worker("test", "late-test")
        self.tp_command("receive-stop")
        with self.assertRaises(Hold):
            self.confirm_worker("implementation", "bound")
        self.confirm_worker("test", "late-test")
        self.worker("implementation", "ended", "bound")
        self.hub("stopped", "one", "ended")
        self.tp_command("confirm-stop", "ended")
