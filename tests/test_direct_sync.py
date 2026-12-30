"""Two synthetic actors. No vendor software, login, or model calls."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import test_manual
import test_session_setup
from thinkrelay import (connect, direct_commands, mailbox, manual, manual_approval,
                        manual_session, session_check, session_setup)
from thinkrelay.validation import Hold


class DirectSync(unittest.TestCase):
    def setUp(self):
        fixture = test_manual.ManualSessions()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.pair(tp_approval=True)
        self.root = fixture.root
        self.fixture = fixture
        self.hub = fixture.hub
        self.owner = fixture.owner
        self.tp = manual.partner_binding(self.root, fixture.tp)

    def submit(self, rid="task"):
        self.fixture.approved_job(rid)
        self.hub("take", rid)
        receipt = self.hub("ack", rid)
        self.assertTrue(receipt["owner_approval"]["delegate_once"])

    def update(self, action, rid="task", **extra):
        result = direct_commands.tp_update(self.root, self.tp, action, request_id=rid, **extra)
        for key in ("delegate_once", "launch_authorized", "send_authorized", "resume_authorized"):
            self.assertFalse(result[key])
        return result

    def read(self, notice="n1", rid="task"):
        return self.update("read-update", rid, notice_id=notice)

    def ack(self, notice="n1", resolution="recorded", receipt=None):
        receipt = receipt or self.read(notice)["receipt"]
        return self.update("ack-update", notice_id=notice,
                           acknowledgement=dict(receipt=receipt, resolution=resolution))

    def test_change_wakes_tp_before_reply_and_hub_receives_scope_check(self):
        self.submit()
        with ThreadPoolExecutor(2) as pool:
            tp = pool.submit(self.owner, "wait")
            post = self.hub("change", "task", "n1", "same", text="narrow-format\n")
            self.assertEqual(post["disposition"], "notify_change")
            report = tp.result(timeout=6)
            self.assertEqual(report["pending"], [])
            self.assertEqual(report["update_pending"], ["task"])
            self.assertNotIn("narrow-format", str(report))
            self.assertNotIn("narrow-format", str(self.hub("status")))
            self.assertNotIn("receipt", str(self.update("updates")))
            with self.assertRaisesRegex(Hold, "direct_update_unresolved"):
                self.hub("reply", "task", text="premature")
            wait = pool.submit(self.hub, "wait-update", "task", "n1")
            update = self.read()
            self.assertEqual(update["summary"], "narrow-format")
            self.assertEqual(self.read(), update)
            with self.assertRaisesRegex(Hold, "invalid_receipt"):
                self.ack(resolution="scope_matches", receipt="a"*64)
            self.assertFalse(self.ack(resolution="scope_matches")["duplicate"])
            answer = wait.result(timeout=6)
            self.assertTrue(answer["acknowledged"])
            self.assertFalse(answer["update_hold"] or answer["delegate_once"])
        self.assertTrue(self.ack(resolution="scope_matches")["duplicate"])
        with self.assertRaisesRegex(Hold, "message_conflict"):
            self.ack()
        self.assertNotIn("owner_approval", self.hub("ack", "task"))
        self.hub("reply", "task", text="original result")
        self.assertEqual(self.owner("take", "task")["text"], "original result")
        self.assertEqual(self.owner("ack", "task")["status"], "collected")
        with self.assertRaisesRegex(Hold, "already_closed"):
            self.hub("change", "task", "late", "same", text="after completion")

    def test_expansion_unknown_and_resume_cannot_be_confirmed_as_in_scope(self):
        self.submit()
        self.hub("change", "task", "n1", "expanded", text="extra")
        self.assertEqual(self.read()["disposition"], "review_required")
        with self.assertRaisesRegex(Hold, "review_required"):
            self.ack(resolution="scope_matches")
        self.ack()
        with self.assertRaisesRegex(Hold, "message_conflict"):
            self.ack(resolution="scope_matches")
        self.hub("change", "task", "n2", "unknown", text="ambiguous")
        self.assertEqual(self.read("n2")["disposition"], "reconcile_first")
        self.ack("n2")
        self.assertTrue(self.hub("status")["requests"]["task"]["update_hold"])
        with self.assertRaisesRegex(Hold, "direct_update_unresolved"):
            self.hub("reply", "task", text="late")
        self.assertEqual(self.hub("stop", "task")["status"], "stop_requested")
        self.update("receive-stop")
        self.hub("resume", "task", "n3", text="resume request")
        self.ack("n3")
        with self.assertRaises(Hold):
            self.hub("reply", "task", text="after resume request")
        self.assertEqual(self.update("updates")["requests"]["task"]["state"], "stop_received")

    def test_concurrent_identical_events_and_conflicts_are_not_new_approvals(self):
        self.submit()
        def post(text):
            return self.hub("change", "task", "n1", "same", text=text)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(post, ["first", "first"]))
        self.assertCountEqual([r["duplicate"] for r in results], [True, False])
        with self.assertRaisesRegex(Hold, "message_conflict"):
            post("second")
        self.assertEqual(self.read()["summary"], "first")
        self.hub("change", "task", "n2", "same", text="later")
        self.assertEqual(self.read("n2")["disposition"], "reconcile_first")
        with self.assertRaisesRegex(Hold, "review_required"):
            self.ack(resolution="scope_matches")
        self.ack()
        self.assertTrue(self.update("updates")["requests"]["task"]["update_conflict"])
        with self.assertRaisesRegex(Hold, "review_required"):
            self.ack("n2", "scope_matches")
        with self.assertRaisesRegex(Hold, "invalid_receipt"):
            self.ack("n2", receipt=self.read()["receipt"])
        self.ack("n2")
        self.assertTrue(self.hub("wait-update", "task", "n1")["update_hold"])

    def test_stop_priority_receipt_worker_report_and_confirmation(self):
        self.submit()
        self.hub("worker", "task", "implementation", "started", "native-a")
        self.hub("change", "task", "n1", "same", text="requested")
        with self.assertRaisesRegex(Hold, "stop_required"):
            self.hub("stopped", "task", "ended")
        with ThreadPoolExecutor(1) as pool:
            waiter = pool.submit(self.hub, "wait-update", "task", "n1")
            self.hub("stop", "task")
            self.assertEqual(waiter.result(timeout=6)["status"], "stop_requested")
        self.assertTrue(self.hub("stop", "task")["duplicate"])
        with self.assertRaisesRegex(Hold, "review_required"):
            self.ack(resolution="scope_matches")
        with self.assertRaisesRegex(Hold, "stop_receipt_required"):
            self.update("confirm-stop", workers="ended")
        self.assertEqual(self.update("receive-stop")["status"], "stop_received")
        self.assertTrue(self.update("receive-stop")["duplicate"])
        with self.assertRaisesRegex(Hold, "update_pending"):
            self.update("confirm-stop", workers="ended")
        self.ack()
        with self.assertRaisesRegex(Hold, "workers_unverified"):
            self.update("confirm-stop", workers="ended")
        self.hub("worker", "task", "implementation", "ended", "native-a")
        self.hub("worker", "task", "test", "not_started")
        self.hub("stopped", "task", "ended")
        self.assertEqual(self.update("updates", wait=1)["update_pending"], ["task"])
        with self.assertRaisesRegex(Hold, "workers_unverified"):
            self.update("confirm-stop", workers="none")
        self.assertEqual(session_check.check_session(self.root, "sample")["reason"], "reconcile_first")
        result = self.update("confirm-stop", workers="ended")
        self.assertEqual(result["status"], "stop_confirmed")
        self.assertTrue(self.update("confirm-stop", workers="ended")["duplicate"])
        with self.fixture.listening():
            self.assertEqual(session_check.check_session(self.root, "sample")["reason"], "ready_for_approval")
        self.assertFalse(self.owner("status")["update_pending"])
        with self.assertRaisesRegex(Hold, "already_closed"):
            self.hub("resume", "task", "n2", text="restart")
        with self.assertRaises(Hold):
            self.hub("reply", "task", text="not allowed")

    def test_early_change_blocks_first_delegation_and_stop_can_supersede_it(self):
        self.fixture.approved_job("task")
        self.hub("take", "task")
        self.hub("change", "task", "n1", "same", text="before ack")
        self.assertEqual(self.read()["disposition"], "reconcile_first")
        with self.assertRaisesRegex(Hold, "direct_update_unresolved"):
            self.hub("ack", "task")
        self.owner("stop", "task")
        self.hub("take", "task")
        self.hub("ack-stop", "task")
        self.hub("stopped", "task", "none")
        self.ack()
        self.assertEqual(self.update("confirm-stop", workers="none")["status"], "stop_confirmed")

    def test_late_change_during_reply_claim_is_not_silently_lost(self):
        self.submit()
        self.hub("reply", "task", text="old")
        with self.assertRaisesRegex(Hold, "stop_required"):
            self.update("receive-stop")
        self.owner("take", "task")
        self.hub("change", "task", "n1", "same", text="new")
        self.assertEqual(self.read()["disposition"], "reconcile_first")
        with self.assertRaisesRegex(Hold, "direct_update_unresolved"):
            self.owner("ack", "task")
        self.hub("stop", "task")
        self.update("receive-stop")
        self.assertEqual(self.owner("status")["requests"]["task"]["state"], "stop_received")

    def test_transaction_rolls_back_if_interrupted_after_stop_claim(self):
        self.submit()
        self.hub("stop", "task")
        operate = mailbox._operate
        def interrupt(*args, **kwargs):
            if args[3] == "ack":
                raise Hold("interrupted", "test")
            return operate(*args, **kwargs)
        with patch.object(mailbox, "_operate", side_effect=interrupt):
            with self.assertRaisesRegex(Hold, "interrupted"):
                self.update("receive-stop")
        self.assertEqual(self.update("updates")["requests"]["task"]["state"], "stop_requested")
        self.assertEqual(self.update("receive-stop")["status"], "stop_received")

    def test_wrong_role_pair_id_input_and_receipt(self):
        self.submit()
        with self.assertRaisesRegex(Hold, "wrong_role"):
            mailbox.execute(self.root, "direct", dict(self.tp, request_id="task", notice_id="n1",
                                                      instruction="change", scope="same", summary="no"))
        for text in ("", "line\ntwo", "a"*513, "unsafe\x1b"):
            with self.assertRaisesRegex(Hold, "invalid_summary"):
                self.hub("change", "task", "n1", "same", text=text)
        with self.assertRaises(Hold):
            self.hub("change", "task", "n1", "same", text="other", room="second-hub")
        self.hub("change", "task", "n1", "same", text="private")
        with self.assertRaisesRegex(Hold, "pair_changed"):
            mailbox.execute(self.root, "read-update", dict(self.tp, pair_id="0"*64,
                                                           request_id="task", notice_id="n1"))
        with self.assertRaisesRegex(Hold, "unknown_notice"):
            self.read("another")
        with self.assertRaises(Hold):
            self.update("ack-update", notice_id="n1", acknowledgement=dict(
                receipt=self.read()["receipt"], resolution="scope_matches", delegate_once=True))
        self.assertFalse(self.read()["acknowledged"])

    def test_conflict_after_receipt_persists_until_confirmed_stop(self):
        self.submit()
        self.hub("worker", "task", "test", "started", "native-b")
        self.hub("change", "task", "n1", "same", text="original")
        self.ack(resolution="scope_matches")
        for _ in range(2):
            with self.assertRaisesRegex(Hold, "message_conflict"):
                self.hub("change", "task", "n1", "same", text="replacement")
        self.assertEqual(self.update("updates", wait=1)["update_pending"], ["task"])
        self.assertEqual(self.read()["summary"], "original")
        self.assertTrue(self.hub("wait-update", "task", "n1")["update_hold"])
        with self.assertRaisesRegex(Hold, "direct_update_unresolved"):
            self.hub("reply", "task", text="obsolete")
        self.hub("stop", "task")
        self.update("receive-stop")
        self.hub("worker", "task", "test", "ended", "native-b")
        self.hub("worker", "task", "implementation", "not_started")
        self.hub("stopped", "task", "ended")
        self.update("confirm-stop", workers="ended")
        self.assertFalse(self.update("updates")["update_pending"])

    def test_revocation_while_waiting_invalidates_previous_receipt(self):
        self.submit()
        self.hub("change", "task", "n1", "same", text="draft")
        receipt = self.read()["receipt"]

        def revoke(_):
            connect.execute(self.root, "revoke", dict(manual.target("sample", "thinking_partner"),
                            registration_id=self.tp["registration_id"]))

        with patch.object(direct_commands, "time") as clock:
            clock.sleep.side_effect = revoke
            with self.assertRaises(Hold):
                self.hub("wait-update", "task", "n1")
            clock.sleep.assert_called_once()
        with self.assertRaises(Hold):
            self.ack(resolution="scope_matches", receipt=receipt)
        with self.assertRaises(Hold):
            self.hub("reply", "task", text="after revocation")

    def test_legacy_join_never_implicitly_enables_new_protocol(self):
        from types import SimpleNamespace
        log = SimpleNamespace(events=[
            dict(kind="join", sender="thinking_partner", pair="one", direct_version=1),
            dict(kind="join", sender="hub", pair="one"),
            dict(kind="request", sender="thinking_partner", pair="one", request_id="task", text="demo")])
        log.append = log.events.append
        def call(action, **extra):
            return mailbox._operate(log, "one", "hub", action,
                                    dict(request_id="task", pair_id="one", role="hub", **extra))
        call("join")
        self.assertFalse(call("status")["direct_supported"])
        with self.assertRaisesRegex(Hold, "direct_protocol_required"):
            call("direct", notice_id="n1", instruction="change", scope="same", summary="no")
        self.assertEqual(call("stop")["status"], "stop_requested")


class GeneratedDirectSync(unittest.TestCase):
    def test_generated_hub_and_partner_cli(self):
        # This Python process only anchors the generated relay, as in test_session_setup.
        fixture = test_session_setup.Setup()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.prepare(tp_approval=True)
        binary = fixture.root.parent / "claude"
        binary.symlink_to("/usr/bin/python3")
        program = """
import json, subprocess, sys
for line in sys.stdin:
    args, summary = json.loads(line)
    r = subprocess.run(["./relay", *args], input=summary, text=True, capture_output=True, timeout=10)
    print(json.dumps([r.returncode, json.loads(r.stdout)]), flush=True)
"""
        env = dict(fixture.env, HOME=str(fixture.home), LANG="C.UTF-8",
                   PYTHONPATH=str(Path(manual.__file__).parent.parent))
        def tp(*args, data=None, thread="synthetic-tp", code=0):
            result = subprocess.run([sys.executable, "-BPS", "-m", "thinkrelay", "session",
                                     *args, "--project-id", "sample"], cwd=fixture.root,
                                    env=dict(env, CODEX_THREAD_ID=thread), capture_output=True,
                                    input=json.dumps(data), timeout=12, text=True)
            self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
            if code:
                self.assertNotIn("fixture-change", result.stdout + result.stderr)
                return
            report = json.loads(result.stdout)
            self.assertFalse(report["launch_authorized"] or report["send_authorized"])
            return report

        with subprocess.Popen([binary, "-IBS", "-c", program], cwd=fixture.folder, text=True,
                              env=dict(CLAUDE_CODE_SESSION_ID="fixture-room", PATH="/usr/bin:/bin"),
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            def hub(*args, text=""):
                import select
                print(json.dumps([args, text]), file=child.stdin, flush=True)
                self.assertTrue(select.select([child.stdout], [], [], 12)[0])
                code, report = json.loads(child.stdout.readline())
                self.assertEqual(code, 0, report)
                return report

            try:
                self.assertEqual(hub("start", "--tp-approval")["status"], "hub_ready")
                fixture.step("accept", "reuse_connection")
                actor = session_setup.partner(fixture.root, "sample")
                decision = manual_approval.proposal(actor, "demo", "fixture", expires_at=int(time.time()) + 90)
                fd = os.open(fixture.store, os.O_RDONLY | os.O_DIRECTORY)
                self.addCleanup(os.close, fd)
                with manual_session.listener(fd, "manual-" + fixture.invite + ".json"):
                    manual_approval.submit(fixture.root, actor, "demo", "fixture",
                                           approved=decision, decision_id="setup-demo")
                self.assertEqual(hub("take", "demo")["text"], "fixture")
                self.assertEqual(hub("ack", "demo")["status"], "received")
                for slot in ("implementation", "test"):
                    hub("worker", "demo", slot, "started", "fixture-" + slot)
                hub("worker", "demo", "implementation", "ended", "fixture-implementation")
                hub("change", "demo", "n1", "same", text="fixture-change\n")
                request = ["--request-id", "demo"]
                notice = [*request, "--notice-id", "n1"]
                tp("read-update", *notice, thread="other", code=2)
                status = tp("updates", "--wait", "1")
                self.assertTrue(status["direct_supported"])
                self.assertEqual(status["update_pending"], ["demo"])
                self.assertNotIn("fixture-change", str(status))
                item = tp("read-update", *notice)
                self.assertEqual(item["summary"], "fixture-change")
                tp("ack-update", *notice, data=dict(receipt=item["receipt"], resolution="scope_matches"))
                self.assertFalse(hub("wait-update", "demo", "n1")["update_hold"])
                hub("stop", "demo")
                self.assertEqual(tp("updates")["pending"], ["demo"])
                self.assertEqual(tp("receive-stop", *request)["status"], "stop_received")
                tp("confirm-stop", *request, "--workers", "ended", code=2)
                self.assertEqual(hub("worker", "demo", "implementation", "running",
                                     "fixture-implementation")["action"], "skip_ended")
                self.assertEqual(hub("worker", "demo", "test", "running", "fixture-test")["action"],
                                 "stop_once")
                self.assertEqual(hub("worker", "demo", "test", "running", "fixture-test")["action"],
                                 "await_exit")
                hub("worker", "demo", "test", "ended", "fixture-test")
                hub("stopped", "demo", "ended")
                result = tp("confirm-stop", *request, "--workers", "ended")
                self.assertEqual(result["status"], "stop_confirmed")
                self.assertEqual(tp("updates")["update_pending"], [])

                # A previously launched task exited before its ID could be recorded.
                decision = manual_approval.proposal(actor, "race", "fixture", expires_at=int(time.time()) + 90)
                with manual_session.listener(fd, "manual-" + fixture.invite + ".json"):
                    manual_approval.submit(fixture.root, actor, "race", "fixture",
                                           approved=decision, decision_id="setup-race")
                hub("take", "race")
                hub("ack", "race")
                manual.exchange(fixture.root, actor, "stop", "race")
                hub("take", "race")
                hub("ack-stop", "race")
                hub("worker", "race", "test", "not_started")
                check = hub("worker", "race", "implementation", "late_ended", "fixture-late")
                self.assertEqual(check["action"], "await_tp")
                request = ["--request-id", "race"]
                proof = dict(slot="implementation", task_id="fixture-late")
                self.assertNotIn("fixture-late", str(tp("updates")))
                tp("confirm-worker", *request, data=proof, thread="other", code=2)
                tp("confirm-worker", *request, data=dict(proof, task_id="other"), code=2)
                matched = tp("confirm-worker", *request, data=proof)
                self.assertEqual(matched["action"], "confirmed_ended")
                self.assertNotIn("fixture-late", str(matched))
                hub("stopped", "race", "ended")
                self.assertEqual(tp("confirm-stop", *request, "--workers", "ended")["status"],
                                 "stop_confirmed")
            finally:
                child.stdin.close()
                child.wait(timeout=12)
