"""Two user-selected sessions, no model, credentials or user settings."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from unittest.mock import patch
import zipfile

import test_adapter
from thinkrelay import connect, mailbox, manual, manual_approval, manual_session, session_check
from thinkrelay.adapter import digest
from thinkrelay.validation import Hold


class ManualSessions(test_adapter.Prepared):
    def setUp(self):
        super().setUp()
        self.tp = self.register()
        self.invite = manual.invitation(self.root, self.tp)
        self.room = "mock-desktop-room"

    def register(self):
        actor = dict(project_id="sample", role="thinking_partner", session_id="fixture",
                     key=secrets.token_hex(32))
        plan = dict(actor, expires_at=int(time.time()) + 240)
        approval = connect.execute(self.root, "plan", plan)["approval"]
        result = connect.execute(self.root, "register", dict(plan, approval=approval))
        return dict(actor, registration_id=result["registration_id"])

    def hub(self, *args, text="", room=None):
        return manual.participant(self.root, "sample", self.invite, room or self.room, args, StringIO(text))

    def owner(self, *args, text=""):
        return manual.partner(self.root, self.tp, args, StringIO(text))

    def pair(self, *, tp_approval=False):
        mailbox.execute(self.root, "init", self.tp)
        result = self.hub("start", "--tp-approval") if tp_approval else self.hub("start")
        self.assertEqual(result["status"], "hub_ready")
        self.assertFalse(result["launch_authorized"])
        self.assertEqual(result["tp_approval"], tp_approval)
        self.assertEqual(self.owner("accept")["status"], "paired")
        self.assertEqual(self.owner("status")["tp_approval"], tp_approval)

    @contextmanager
    def listening(self):
        # Hold the actual listener lock. The test drives take/ack explicitly.
        folder = os.open(self.root / ".thinkrelay/sessions", os.O_DIRECTORY | os.O_RDONLY)
        try:
            with manual_session.listener(folder, "manual-" + self.invite + ".json"):
                yield
        finally:
            os.close(folder)

    def approved_job(self, rid="one", *, send=True):
        partner = manual.partner_binding(self.root, self.tp)
        text = "Python と独立したテストの提案"
        approved = manual_approval.proposal(partner, rid, text, expires_at=int(time.time()) + 60)
        args = dict(root=self.root, partner=partner, rid=rid, text=text,
                    approved=approved, decision_id="synthetic-decision")
        if send:
            with self.listening():
                self.assertEqual(manual_approval.submit(**args)["status"], "pending")
        return args

    def diagnostic(self, expected, *, project="sample"):
        report = session_check.check_session(self.root, project)
        self.assertEqual(report["reason"], expected, report)
        self.assertEqual(report["decision"], "clear" if expected == "ready_for_approval" else "hold")
        self.assertFalse(report["send_authorized"] or report["launch_authorized"])
        for token in (self.tp["key"], self.tp["registration_id"], self.invite, self.room,
                      "private-job", "private-text", str(self.root)):
            self.assertNotIn(token, str(report))
        return report

    def test_diagnostic_before_pairing_and_without_approval_profile(self):
        self.diagnostic("start_hub")
        self.hub("start")
        self.diagnostic("finish_pairing")
        self.owner("accept")
        with self.listening():
            self.diagnostic("approval_not_enabled")
        self.owner("request", "private-job", text="private-text")
        self.assertEqual(self.diagnostic("reconcile_first")["outstanding"], 1)
        (self.root / ".thinkrelay/state/STOP").touch()
        self.diagnostic("project_stopped")
        self.diagnostic("project_mismatch", project="other")

    def test_idle_after_diagnosis_prevents_post_and_does_not_consume_decision(self):
        self.pair(tp_approval=True)
        job = self.approved_job(send=False)
        with self.listening():
            self.diagnostic("ready_for_approval")
        self.diagnostic("check_listener")
        with self.assertRaisesRegex(Hold, "check_listener"):
            manual_approval.submit(**job)
        self.assertEqual(self.owner("status")["requests"], {})
        with self.listening():
            self.assertFalse(manual_approval.submit(**job)["duplicate"])

    def test_concurrent_approved_posts_recheck_under_mailbox_lock(self):
        self.pair(tp_approval=True)

        def post(name):
            job = self.approved_job(name, send=False)
            try:
                return manual_approval.submit(**dict(job, decision_id=name))["status"]
            except Hold as exc:
                return exc.args[0]

        with self.listening(), ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(post, ("first", "second")), ["pending", "reconcile_first"])
            self.assertEqual(self.diagnostic("reconcile_first")["outstanding"], 1)
        self.assertEqual(len(self.hub("status")["pending"]), 1)

    def test_approved_post_reaches_real_local_wait_and_blocks_until_collected(self):
        self.live_pair()
        job = self.approved_job(send=False)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.hub, "wait")
            try:
                deadline = time.monotonic() + 6
                while self.owner("status")["listener"] != "waiting":
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                self.diagnostic("ready_for_approval")
                self.assertEqual(manual_approval.submit(**job)["status"], "pending")
                self.assertEqual(future.result(timeout=6)["pending"], ["one"])
            finally:
                if not future.done():
                    (self.root / ".thinkrelay/state/STOP").touch()
        self.hub("take", "one")
        self.assertTrue(self.hub("ack", "one")["owner_approval"]["delegate_once"])
        self.diagnostic("reconcile_first")
        self.hub("reply", "one", text="success")
        self.owner("take", "one")
        self.owner("ack", "one")
        self.diagnostic("check_listener")

    def test_diagnosis_until_collected_and_after_stop_receipt(self):
        self.pair(tp_approval=True)
        with self.listening():
            self.owner("request", "private-job", text="private-text")
            for who, operation in ((self.hub, "take"), (self.hub, "ack"), (self.hub, "reply"),
                                   (self.owner, "take"), (self.owner, "ack")):
                self.diagnostic("reconcile_first")
                who(operation, "private-job", text="private-text")
            self.diagnostic("ready_for_approval")
            self.owner("request", "new", text="test")
            self.owner("stop", "new")
            self.hub("take", "new")
            self.hub("ack-stop", "new")
            self.diagnostic("reconcile_first")

    def test_cli_session_check_hides_private_data_and_does_not_write(self):
        self.pair(tp_approval=True)
        directory = self.root / ".thinkrelay"
        def snapshot():
            return {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()}

        def run(project, expected):
            cmd = [sys.executable, "-BPS", "-m", "thinkrelay", "session", "check",
                   "--project-id", project]
            env = dict(self.env, PYTHONPATH=str(Path(__file__).parents[1] / "src"))
            result = subprocess.run(cmd, cwd=self.root, env=env, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0 if expected == "ready_for_approval" else 2,
                             result.stderr)
            self.assertEqual(json.loads(result.stdout), self.diagnostic(expected, project=project))

        before = snapshot()
        with self.listening():
            run("sample", "ready_for_approval")
            run("different", "project_mismatch")
        run("sample", "check_listener")
        self.assertEqual(before, snapshot())

    def test_missing_journal_does_not_report_ready_or_reset_state(self):
        self.pair(tp_approval=True)
        database = self.root / ".thinkrelay/inbox/mailbox.sqlite3"
        database.rename(self.root / "saved")
        with self.listening():
            self.diagnostic("unverified")
        self.assertFalse(database.exists())

    def test_listen_only_pair_holds_before_any_notification(self):
        self.pair()
        with self.assertRaisesRegex(Hold, "hub_tp_approval_not_enabled"):
            self.approved_job()
        self.assertEqual(self.hub("status")["requests"], {})
        self.assertFalse(self.hub("status")["pending"])
        with self.assertRaisesRegex(Hold, "join_policy_changed"):
            self.hub("start", "--tp-approval")
        with self.assertRaisesRegex(Hold, "wrong_role"):
            manual_approval.join_with_tp_approval(self.root, manual.partner_binding(self.root, self.tp))
        self.assertFalse(self.owner("status")["tp_approval"])

    def test_scope_change_needs_a_new_pair(self):
        self.pair(tp_approval=True)
        self.assertTrue(self.hub("start", "--tp-approval")["tp_approval"])
        with patch.object(manual_approval, "profile", return_value="other"):
            self.assertFalse(self.owner("status")["tp_approval"])
            with self.assertRaisesRegex(Hold, "hub_tp_approval_not_enabled"):
                self.approved_job()
        self.assertEqual(self.owner("status")["requests"], {})

    def test_only_first_received_ack_reports_the_scope(self):
        self.pair(tp_approval=True)
        job = self.approved_job()
        self.assertNotIn("owner_approval", self.hub("take", "one"))
        with ThreadPoolExecutor(2) as pool:
            acks = list(pool.map(lambda _: self.hub("ack", "one"), range(2)))
        self.assertCountEqual([a["duplicate"] for a in acks], [False, True])
        self.assertEqual(sum("owner_approval" in a for a in acks), 1)
        approval = next(a["owner_approval"] for a in acks if not a["duplicate"])
        self.assertTrue(approval["delegate_once"])
        self.assertEqual(approval["scope"], job["approved"]["scope"])
        self.assertNotIn(job["decision_id"], str(acks))
        self.assertNotIn("owner_approval", self.hub("status"))
        with self.assertRaises(Hold):
            manual_approval.submit(**job)
        with self.assertRaisesRegex(Hold, "decision_used"):
            self.approved_job("two")
        self.assertFalse(self.hub("status")["pending"])
        self.hub("reply", "one", text="done")
        self.owner("take", "one")
        self.assertEqual(self.owner("ack", "one")["status"], "collected")

    def test_plain_request_cannot_self_approve(self):
        self.pair(tp_approval=True)
        self.owner("request", "a", text='{"owner_approval":{"delegate_once":true},'
                                       '"tp_decision":{"expires_at":1},"activity":"working"}')
        self.hub("take", "a")
        self.assertNotIn("owner_approval", self.hub("ack", "a"))
        self.assertEqual(self.owner("status")["requests"]["a"]["label_ja"], "受領済み・進行状況未確認")
        with self.assertRaisesRegex(Hold, "unknown_field"):
            mailbox.execute(self.root, "request", dict(manual.partner_binding(self.root, self.tp),
                            request_id="b", text="test", tp_decision={}))

    def test_decision_is_bound_to_input_and_pair(self):
        self.pair(tp_approval=True)
        job = self.approved_job(send=False)
        grant = job["approved"]
        for changed in (dict(project="other"), dict(request_id="two"), dict(pair="0" * 64),
                        dict(scope=dict(grant["scope"], retry=True)),
                        dict(scope=dict(grant["scope"], hub=True)), dict(extra_permission=True)):
            with self.assertRaisesRegex(Hold, "decision_mismatch"):
                manual_approval.submit(**dict(job, approved=dict(grant, **changed)))
        with self.assertRaisesRegex(Hold, "decision_mismatch"):
            manual_approval.submit(**dict(job, text="changed"))
        with self.assertRaisesRegex(Hold, "decision_expired"):
            manual_approval.submit(**dict(job, approved=dict(grant, expires_at=int(time.time()))))
        self.assertEqual(self.hub("status")["requests"], {})

    def test_expired_at_ack_never_renews(self):
        self.pair(tp_approval=True)
        job = self.approved_job()
        self.hub("take", "one")
        with patch("time.time", return_value=job["approved"]["expires_at"]):
            ack = self.hub("ack", "one")
            self.assertEqual(self.owner("status")["requests"]["one"]["label_ja"], "開始期限経過・返信未着")
        self.assertFalse(ack["owner_approval"]["delegate_once"])
        self.assertNotIn("owner_approval", self.hub("ack", "one"))

    def test_start_deadline_changes_only_the_display_and_allows_late_reply(self):
        self.pair(tp_approval=True)
        job = self.approved_job()
        self.hub("take", "one")
        self.hub("ack", "one")
        deadline = job["approved"]["expires_at"]
        with patch("time.time", return_value=deadline - 1):
            self.assertEqual(self.owner("status")["requests"]["one"]["label_ja"], "受領済み・進行状況未確認")
        with patch("time.time", return_value=deadline):
            report = self.owner("status")
            self.assertEqual(report["requests"]["one"]["state"], "received")
            self.assertEqual(report["requests"]["one"]["label_ja"], "開始期限経過・返信未着")
            self.assertNotIn("tp_decision", str(report))
            self.assertNotIn("expires_at", str(report))
            self.hub("reply", "one", text="late report")
            self.assertEqual(self.owner("wait")["requests"]["one"]["label_ja"], "返信あり・回収待ち")
            self.owner("take", "one")
            self.owner("ack", "one")
            self.assertEqual(self.owner("status")["requests"]["one"]["label_ja"], "回収済み")

    def test_stop_supersedes_pending_approval(self):
        self.pair(tp_approval=True)
        self.approved_job()
        self.hub("take", "one")
        self.owner("stop", "one")
        with self.assertRaises(Hold):
            self.hub("ack", "one")
        self.assertEqual(self.hub("take", "one")["kind"], "stop")
        self.assertEqual(self.hub("ack-stop", "one")["status"], "stop_received")

    def test_separate_participation(self):
        self.assertEqual(self.owner("status")["status"], "no_active_hub")
        self.assertEqual(self.hub("start"), self.hub("start"))
        self.assertEqual(self.owner("status")["status"], "awaiting_accept")
        with self.assertRaisesRegex(Hold, "pair_not_joined"):
            self.owner("request", "a", text="work")
        with self.assertRaisesRegex(Hold, "different_hub_session"):
            self.hub("start", room="someone-else")
        self.assertEqual(self.owner("accept")["status"], "paired")
        self.assertEqual(self.hub("status")["status"], "paired")

    def test_two_jobs_reply_and_stop(self):
        self.pair()
        for rid in ("one", "two"):
            self.assertFalse(self.owner("request", rid, text="試験")["duplicate"])
            self.assertEqual(self.hub("wait")["pending"], [rid])
            letter = self.hub("take", rid)
            self.assertEqual(letter["text"], "試験")
            self.assertNotIn("receipt", letter)
            with self.assertRaises(Hold):
                self.hub("reply", rid, text="early")
            self.hub("ack", rid)
            self.assertEqual(self.hub("reply", rid, text="結果")["status"], "answered")
            self.assertEqual(self.owner("take", rid)["text"], "結果")
            self.assertEqual(self.owner("ack", rid)["status"], "collected")
        self.owner("request", "three", text="stop test")
        self.hub("stop", "three")
        self.assertEqual(self.owner("take", "three")["kind"], "stop")
        self.assertEqual(self.owner("ack-stop", "three")["status"], "stop_received")
        with self.assertRaises(Hold):
            self.hub("reply", "three", text="too late")
        self.assertFalse(self.owner("status")["pending"])

    def test_lost_read_and_stop(self):
        self.pair()
        self.owner("request", "a", text="synthetic")
        self.hub("take", "a")
        self.assertEqual(self.owner("status")["unconfirmed"], ["a"])
        with self.assertRaises(Hold):
            self.hub("take", "a")
        self.owner("stop", "a")
        self.assertEqual(self.hub("take", "a")["kind"], "stop")
        with self.assertRaises(Hold):
            self.hub("ack", "a")
        self.assertEqual(self.hub("ack-stop", "a")["status"], "stop_received")

    def test_wait_before_partner_accepts(self):
        self.hub("start")
        with ThreadPoolExecutor(1) as pool:
            f = pool.submit(self.hub, "wait")
            self.owner("accept")
            self.owner("request", "a", text="one")
            self.assertEqual(f.result(timeout=8)["pending"], ["a"])

    def live_pair(self):
        # A disposable local process stands in for the Code session. No vendor CLI.
        binary = self.root.parent / "claude"
        binary.symlink_to("/usr/bin/sleep")
        child = subprocess.Popen([str(binary), "120"])
        self.addCleanup(child.wait, timeout=5)
        self.addCleanup(child.terminate)
        stamp = manual_session.process(child.pid)
        self.assertEqual(stamp["name"], "claude")
        self.enterContext(patch.object(manual_session, "claude_parent", return_value=stamp))
        self.pair(tp_approval=True)
        self.assertEqual(self.owner("status")["lifetime"], "fixed")
        self.assertFalse(self.owner("follow-session")["launch_authorized"])
        self.assertEqual(self.owner("follow-session")["lifetime"], "hub_session")
        return child

    def test_wait_across_idle_and_registration_deadlines(self):
        self.live_pair()
        real = time.time()
        with patch.object(mailbox, "time", wraps=time) as clock:
            tick = 0

            def jump(_):
                nonlocal tick
                tick += 1
                self.assertLessEqual(tick, 2)
                clock.monotonic.return_value = tick * 90000
                if tick == 2:
                    self.owner("request", "late", text="hello")

            clock.monotonic.return_value = 0
            clock.sleep.side_effect = jump
            with patch.object(manual, "time", clock), patch.object(connect, "time", clock):
                clock.time.side_effect = lambda: real + tick * 90000
                self.assertEqual(self.hub("wait")["pending"], ["late"])
                self.assertEqual(tick, 2)
                self.assertEqual(self.hub("take", "late")["text"], "hello")
                self.assertNotIn("owner_approval", self.hub("ack", "late"))
                self.hub("reply", "late", text="done")
                self.assertEqual(self.owner("take", "late")["text"], "done")
                self.assertEqual(self.owner("ack", "late")["status"], "collected")
                self.assertEqual(self.owner("status")["listener"], "idle")
                # Connect notice authorization still expires at its original deadline.
                with self.assertRaisesRegex(Hold, "registration_expired"):
                    connect.execute(self.root, "resume", self.tp)

    def test_live_session_does_not_renew_delegation(self):
        self.live_pair()
        job = self.approved_job()
        self.hub("take", "one")
        with patch("time.time", return_value=job["approved"]["expires_at"] + 90000):
            self.assertFalse(self.hub("ack", "one")["owner_approval"]["delegate_once"])

    def test_dead_process_cannot_restore_or_reassign_pair(self):
        child = self.live_pair()
        child.terminate()
        child.wait(timeout=5)
        self.diagnostic("reconnect")
        for operation in ("follow-session", "status"):
            with self.assertRaisesRegex(Hold, "hub_session_ended"):
                self.owner(operation)
        with self.assertRaises(Hold):
            self.hub("start", "--tp-approval")
        with self.assertRaisesRegex(Hold, "hub_session_ended"):
            self.owner("request", "two", text="must not be delivered")

    def test_wrong_process_and_reused_pid(self):
        child = self.live_pair()
        stamp = manual_session.process(child.pid)
        self.assertFalse(manual_session.alive(dict(stamp, start=stamp["start"] + 1)))
        self.assertFalse(manual_session.alive(dict(stamp, boot="another-boot")))
        with patch.object(manual_session, "claude_parent", return_value=None):
            with self.assertRaisesRegex(Hold, "different_hub_process"):
                self.hub("status")
        with self.assertRaisesRegex(Hold, "different_hub_session"):
            self.hub("wait", room="other")

    def test_no_process_or_expired_registration_cannot_opt_in(self):
        with patch.object(manual_session, "claude_parent", return_value=None):
            self.pair()
            with self.assertRaisesRegex(Hold, "hub_process_unverified"):
                self.owner("follow-session")
            self.assertEqual(self.hub("status")["lifetime"], "fixed")
            with patch("time.time", return_value=time.time() + 90000), self.assertRaises(Hold):
                self.owner("follow-session")

    def test_wait_is_exclusive_and_releases_lock_on_error(self):
        self.live_pair()
        def interrupt(_):
            self.assertEqual(self.owner("status")["listener"], "waiting")
            with self.assertRaisesRegex(Hold, "already_listening"):
                self.hub("wait")
            (self.root / ".thinkrelay/state/STOP").touch()

        with patch.object(mailbox, "time", wraps=time) as clock:
            clock.sleep.side_effect = interrupt
            with self.assertRaisesRegex(Hold, "project_stopped"):
                self.hub("wait")
        (self.root / ".thinkrelay/state/STOP").unlink()
        self.assertEqual(self.owner("status")["listener"], "idle")

    def test_wait_ends_on_revocation(self):
        self.live_pair()

        def revoke(_):
            connect.execute(self.root, "revoke", dict(manual.target("sample", "thinking_partner"),
                            registration_id=self.tp["registration_id"]))
        with patch.object(mailbox, "time", wraps=time) as clock:
            clock.sleep.side_effect = revoke
            with self.assertRaises(Hold):
                self.hub("wait")

    def test_running_wait_ends_when_its_owner_exits_even_without_file_changes(self):
        child = self.live_pair()
        with patch.object(mailbox, "time", wraps=time) as clock:
            def exit_parent(_):
                child.terminate()
                child.wait(timeout=5)
                clock.monotonic.return_value = 15

            clock.monotonic.return_value = 0
            clock.sleep.side_effect = exit_parent
            with self.assertRaisesRegex(Hold, "hub_session_ended"):
                self.hub("wait")
            self.assertEqual(clock.sleep.call_count, 1)

    def test_old_wait_blocks_duplicate_until_the_first_process_finishes(self):
        self.live_pair()
        old = subprocess.Popen(["/usr/bin/sleep", "120"])
        self.addCleanup(old.wait, timeout=5)
        self.addCleanup(old.terminate)
        with connect._registry(self.root, write=True) as (data, _, _, folder, check):
            data["roles"]["hub"]["manual_session"]["legacy_wait"] = manual_session.process(old.pid)
            check()
            connect._save(folder, data)
        self.assertEqual(self.owner("status")["listener"], "legacy_wait")
        self.diagnostic("switching")
        with self.assertRaisesRegex(Hold, "already_listening"):
            self.hub("wait")
        old.terminate()
        old.wait(timeout=5)
        self.assertEqual(self.owner("status")["listener"], "idle")
        self.owner("request", "once", text="one")
        self.assertEqual(self.hub("wait")["pending"], ["once"])

    def test_competing_rooms(self):
        def start(room):
            try:
                return self.hub("start", room=room)["status"]
            except Hold:
                return "hold"
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(start, ("a", "b"))), ["hub_ready", "hold"])

    def test_reply_preflight_is_private_and_has_no_session_side_effects(self):
        with patch.object(manual, "_actor", side_effect=AssertionError), \
                patch.object(mailbox, "execute", side_effect=AssertionError):
            for text, reasons in (
                    ("", ["blank"]), (" \r\n\t\u3000", ["blank"]),
                    ("案\u3000案", []), ("a\u00a0b", ["forbidden_character"]),
                    ("a\u200bb\u202ec", ["forbidden_character"]),
                    ("x" * 65536, []), ("漢" * 21845 + "\n", []),
                    ("漢" * 21845 + "a\n", ["byte_limit"]),
                    ("x" * 65537, ["character_limit", "byte_limit"]),
                    ("あ" * 22000 + "\x1b", ["byte_limit", "forbidden_character"])):
                with self.subTest(length=len(text)):
                    result = self.hub("check-reply", text=text)
                    self.assertEqual(result["reasons"], reasons)
                    self.assertEqual(result["characters"], len(text))
                    self.assertEqual(result["utf8_bytes"], len(text.encode()))
                    self.assertEqual(result["forbidden_characters"], "forbidden_character" in reasons)
                    self.assertTrue(result["counts_exact"])
                    self.assertEqual(result["storage"], "not_attempted")
                    self.assertFalse(result["launch_authorized"] or result["send_authorized"])
            report = self.hub("check-reply", text="private-proposal" * 10000 + "\0")
            self.assertIn("input_truncated", report["reasons"])
            self.assertFalse(report["counts_exact"])
            self.assertIsNone(report["forbidden_characters"])
            self.assertNotIn("private-proposal", str(report))

    def test_reply_cli_preserves_exact_input_and_checks_previous_format_offline(self):
        env = dict(PATH="/usr/bin:/bin", HOME=str(self.home), LANG="C.UTF-8",
                   PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        def preview(data, *args, status=2):
            proc = subprocess.run([sys.executable, "-BPS", "-m", "thinkrelay", "session",
                                   "check-reply", *args], env=env, cwd=self.home, input=data,
                                  capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, status, proc.stderr)
            self.assertFalse(proc.stderr)
            self.assertNotIn(b"private", proc.stdout)
            return json.loads(proc.stdout)
        old = ("private" + "案" * 2800 + "\u3000\r\n").encode()
        self.assertEqual(preview(old, status=0)["utf8_bytes"], len(old))
        self.assertEqual(preview(old, "--format", "dev12")["reasons"],
                         ["byte_limit", "forbidden_character"])
        self.assertEqual(preview(b"a" * 5996, "--format", "dev12", status=0)["byte_limit"], 8192)
        self.assertIn("invalid_utf8", preview(b"private\xff")["reasons"])

    def test_recover_existing_results_once_without_authorizing_new_work(self):
        self.pair(tp_approval=True)
        self.approved_job()
        self.hub("take", "one")
        self.assertTrue(self.hub("ack", "one")["owner_approval"]["delegate_once"])
        for role in ("implementation", "test"):
            for op in ("started", "ended"):
                self.hub("worker", "one", role, op, "fixture-" + role)
        text = "案\u3000" * 5000 + "\r\n" + "試験" * 5000 + "\n"
        with patch.object(mailbox, "_once", wraps=mailbox._once) as log:
            invalid = self.hub("reply", "one", text=text + "\u200b")
            self.assertEqual(invalid["storage"], "not_attempted")
            self.assertEqual(invalid["reasons"], ["forbidden_character"])
            self.assertEqual([c.args[1] for c in log.call_args_list], ["plan"])
        before = self.owner("status")
        self.assertEqual(before["requests"]["one"]["state"], "received")
        self.assertEqual(before["pending"], [])
        self.assertEqual(self.hub("check-reply", text=text)["status"], "clear")
        self.assertEqual(self.hub("reply", "one", text=text)["storage"], "saved")
        self.assertNotIn("試験", str(self.owner("status")))
        self.assertEqual(self.owner("take", "one")["text"], text)
        self.assertEqual(self.owner("status")["requests"]["one"]["state"], "taking_reply")
        with self.assertRaises(Hold):
            self.owner("take", "one")
        self.assertEqual(self.owner("ack", "one")["status"], "collected")
        self.assertFalse(self.owner("status")["pending"])
        with self.assertRaisesRegex(Hold, "message_conflict"):
            self.hub("reply", "one", text="different")

    def test_format_clear_does_not_override_stop_or_extend_request_limit(self):
        self.pair()
        with self.assertRaisesRegex(Hold, "invalid_text"):
            self.owner("request", "large", text="x" * 8193)
        self.owner("request", "one", text="実装\u3000提案")
        self.hub("take", "one")
        self.hub("ack", "one")
        self.assertEqual(self.hub("check-reply", text="x" * 8193)["status"], "clear")
        self.owner("stop", "one")
        with self.assertRaises(Hold):
            self.hub("reply", "one", text="x" * 8193)
        self.assertEqual(self.owner("status")["requests"]["one"]["state"], "stop_requested")

    def test_lost_reply_result_requires_reconciliation_even_after_commit(self):
        self.pair()
        self.owner("request", "one", text="proposal")
        self.hub("take", "one")
        self.hub("ack", "one")
        def lose_result():
            self.hub("reply", "one", text="private-result")
            raise OSError("private-detail")
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(manual.output(lose_result, replying=True), 2)
        self.assertNotIn("private", output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["storage"], "unknown")
        self.assertEqual(self.owner("status")["requests"]["one"]["state"], "answered")
        self.assertEqual(self.owner("take", "one")["text"], "private-result")
        self.assertEqual(self.owner("ack", "one")["status"], "collected")

    def test_stale_invitation_and_expiration(self):
        dest = dict(project_id="sample", role="thinking_partner", registration_id=self.tp["registration_id"])
        connect.execute(self.root, "revoke", dest)
        self.tp = self.register()
        with self.assertRaisesRegex(Hold, "partner_changed"):
            self.hub("start")
        self.invite = manual.invitation(self.root, self.tp)
        self.pair()
        with patch("time.time", return_value=time.time() + 500), self.assertRaises(Hold):
            self.hub("status")

    def test_fresh_pair_does_not_adopt_previous_received_job(self):
        self.pair()
        self.owner("request", "old", text="old request")
        self.hub("take", "old")
        self.assertEqual(self.hub("ack", "old")["status"], "received")
        previous = self.invite
        for role in ("hub", "thinking_partner"):
            target = manual.target("sample", role)
            current = connect.execute(self.root, "status", target)
            connect.execute(self.root, "revoke", dict(target, registration_id=current["registration_id"]))
        self.tp = self.register()
        self.invite = manual.invitation(self.root, self.tp)
        self.room = "replacement"
        self.pair(tp_approval=True)
        self.assertEqual(self.owner("status")["requests"], {})
        with self.assertRaisesRegex(Hold, "partner_changed"):
            manual.participant(self.root, "sample", previous, "mock-desktop-room", ["status"], StringIO())
        with self.assertRaisesRegex(Hold, "request_conflict"):
            self.approved_job("old")
        self.approved_job("fresh")
        self.assertEqual(self.hub("wait")["pending"], ["fresh"])

    def test_working_directory_launcher_and_settings(self):
        area = self.root.parent / "manual-hub"
        archive = self.root.parent / "client.zip"
        with zipfile.ZipFile(archive,"w") as package:
            for file in (Path(__file__).parents[1] / "src/thinkrelay").glob("*.py"):
                package.write(file, "thinkrelay/" + file.name)
        args = (self.root, self.tp, area, archive, digest(archive.read_bytes()), b"Synthetic instructions")
        self.assertEqual(manual.prepare(*args, language="ja")["status"], "invited")
        self.assertIn("Hubとして受信を開始してください", (area / "START.md").read_text())
        self.assertEqual((area / "START.md").stat().st_mode & 0o777, 0o600)
        self.assertTrue(json.loads((area / ".claude/settings.json").read_bytes())["disableAllHooks"])
        with self.assertRaisesRegex(Hold, "workspace_exists"):
            manual.prepare(*args)
        def call(*cmd, session=None, ok=True, text=""):
            env = {} if session is None else {"CLAUDE_CODE_SESSION_ID": session}
            r = subprocess.run([str(area / "relay"), *cmd], cwd=area, env=env, capture_output=True,
                               input=text.encode(), timeout=6)
            self.assertEqual(r.returncode, 0 if ok else 2, (r.stderr,r.stdout))
            self.assertNotIn(self.tp["key"].encode(), r.stdout)
            self.assertNotIn(self.room.encode(), r.stdout)
            return json.loads(r.stdout)
        self.assertEqual(call("start", ok=False)["reason"], "open_in_claude_code")
        self.assertTrue(call("start", "--tp-approval", session=self.room)["tp_approval"])
        self.assertEqual(self.owner("accept")["status"], "paired")
        self.assertEqual(call("status", session=self.room)["status"], "paired")
        self.assertEqual(call("status", session="elsewhere", ok=False)["reason"], "different_hub_session")
        # Each Desktop tool call starts a new process. Only the designated
        # conversation can claim the body or complete a reply, even after ack.
        rid = "sample-labels"
        self.owner("request", rid, text="待機と確認の区別")
        notice = call("wait", session=self.room)
        self.assertEqual(notice["pending"], [rid])
        self.assertNotIn("待機", str(notice))
        self.assertEqual(call("take", rid, session=self.room)["text"], "待機と確認の区別")
        self.assertEqual(call("ack", rid, session=self.room)["status"], "received")
        answer = "文案\u3000検証\r\n" + "試験案" * 1400 + "\n"
        self.assertEqual(call("check-reply", session=self.room, text=answer)["utf8_bytes"],
                         len(answer.encode()))
        held = call("reply", rid, session=self.room, text="secret\u200b", ok=False)
        self.assertNotIn("secret", str(held))
        self.assertEqual((held["reason"], held["storage"]), ("invalid_text", "not_attempted"))
        self.assertEqual(call("reply", rid, session="elsewhere", text=answer, ok=False)["reason"],
                         "different_hub_session")
        saved = call("reply", rid, session=self.room, text=answer)
        self.assertEqual((saved["status"], saved["storage"]), ("answered", "saved"))
        conflict = call("reply", rid, session=self.room, text="changed", ok=False)
        self.assertEqual((conflict["reason"], conflict["storage"]), ("message_conflict", "unknown"))
        self.assertEqual(self.owner("take", rid)["text"], answer)
        self.assertEqual(self.owner("ack", rid)["status"], "collected")
        final = call("status", session=self.room)
        self.assertEqual(final["requests"][rid]["state"], "collected")
        self.assertFalse(final["pending"] or final["unconfirmed"])
        self.assertNotIn("文案", str(final))
        self.approved_job()
        self.assertEqual(call("take", "one", session=self.room)["kind"], "request")
        accepted = call("ack", "one", session=self.room)
        self.assertTrue(accepted["owner_approval"]["delegate_once"])
        self.assertNotIn("owner_approval", call("ack", "one", session=self.room))
        (area / ".claude/settings.json").write_text("{}")
        self.assertEqual(call("status", session=self.room, ok=False)["reason"], "launcher_unverified")
