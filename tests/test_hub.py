"""End-to-end bounded Hub against deterministic in-process provider fixtures."""

from contextlib import chdir
import json
import secrets
import threading
import unittest
from unittest.mock import patch

from thinkrelay import adapter, connect, hub, isolation
from thinkrelay.validation import Hold
from test_adapter import Prepared


class Workflow(Prepared):
    def setUp(self):
        super().setUp()
        self.enterContext(chdir(self.root))
        self.job = dict(request_id="ticket", goal="increment by one", mode="files",
                        files=dict(implementation="feature.py", test="test_feature.py"),
                        expires_at=self.job["expires_at"])
        self.enterContext(patch.object(hub.hub_check, "available", return_value=True))
        self.checker = self.enterContext(patch.object(hub.hub_check, "test_files",
            return_value=dict(passed=True, protocol="v1")))
        self.calls = []
        self.barrier = threading.Barrier(2, timeout=5)
        self.revise = False
        self.lose = None
        self.share = False
        self.enterContext(patch.object(isolation, "exchange", self.exchange))

    def exchange(self, item, prompt, check, authorize):
        authorize()
        self.calls.append(item["run_id"])
        key = item["role"]
        facts = {k: item[k] for k in ("vendor", "model", "effort", "run_id")}
        if item["adapter"] == "codex":
            records = [dict(facts, at_ns=1, source="thread/start"),
                       dict(facts, at_ns=4, source="thread/read")]
        else:
            records = [dict(facts, at_ns=2, source="api_request")]
        if self.lose == key:
            raise OSError
        if key == "hub":
            output = json.dumps(dict(implementation="write it", test="test it"))
        elif key == "reviewer":
            if self.revise and item["run_id"].endswith("review-0"):
                output = json.dumps(dict(verdict="reject", finding="returns zero"))
            else:
                output = json.dumps(dict(verdict="pass", finding=""))
        elif item["run_id"].endswith("-fix"):
            output = "def inc(x): return x + 1\n"
        else:
            self.barrier.wait()
            if key == "implementation":
                output = "def inc(x): return 0\n" if self.revise else "def inc(x): return x+1\n"
            else:
                output = ("import unittest, feature\nclass Test(unittest.TestCase):\n"
                          "    def test_it(self): self.assertEqual(feature.inc(1),2)\n")
        session = "same" if self.share and key != "hub" else item["run_id"]
        return dict(output=output, session_digest=adapter.digest(session.encode()),
                    begin_ns=2, end_ns=3, records=records)

    def start(self, resume=False):
        plan = hub.plan(self.root, self.job)
        return hub.run(self.root, self.job, plan["approval"], resume=resume)

    def register_notifications(self, *roles):
        receivers = {}
        routes = {}
        for role in roles:
            sender = dict(project_id="sample", role=role, session_id="receiver-" + role,
                          key=secrets.token_hex(32))
            request = dict(sender, expires_at=self.job["expires_at"] + 60)
            preview = connect.execute(self.root, "plan", request)
            bound = connect.execute(self.root, "register", dict(request, approval=preview["approval"]))
            routes[role] = bound["registration_id"]
            receivers[role] = dict(sender, registration_id=routes[role])
        self.job["notifications"] = routes
        return receivers

    def test_connect_notifications_follow_parallel_collection_and_review(self):
        clients = self.register_notifications("hub", "implementation", "test", "reviewer", "thinking_partner")
        self.revise = True
        item = hub.plan(self.root, self.job)
        events = item["notifications"]["events"]
        self.assertEqual(len(events), 11)
        for role, receiver in clients.items():
            self.assertEqual(connect.execute(self.root, "resume", receiver)["pending"], [])
            self.assertNotIn(receiver["key"], json.dumps(item))
        report = hub.run(self.root, self.job, item["approval"])
        self.assertTrue(report["complete"])
        self.assertEqual(report["revisions"], 2)
        self.assertEqual(len(self.calls), 6)
        for role, receiver in clients.items():
            pending = connect.execute(self.root, "resume", receiver)["pending"]
            expected = sorted(e["notice_id"] for e in events.values() if e["role"] == role)
            self.assertEqual(pending, expected)
            for key in pending:
                self.assertNotIn(self.job["goal"], key)
                self.assertFalse(connect.execute(self.root, "ack", dict(receiver, notice_id=key))["duplicate"])
        self.assertEqual(self.start(True)["report_id"], report["report_id"])
        self.assertEqual(len(self.calls), 6)
        for receiver in clients.values():
            self.assertFalse(connect.execute(self.root, "resume", receiver)["pending"])

    def test_notifications_are_bound_to_approval_and_do_not_run_native(self):
        old = hub.plan(self.root, self.job)
        receiver = self.register_notifications("hub")["hub"]
        preview = hub.plan(self.root, self.job, execution="native")
        self.assertFalse(preview["launch_authorized"])
        self.assertNotIn("approval", preview)
        self.assertIn("notifications", preview)
        with self.assertRaisesRegex(Hold, "approval_mismatch"):
            hub.run(self.root, self.job, old["approval"])
        self.assertFalse(connect.execute(self.root, "resume", receiver)["pending"])
        for routes in ({}, {"hub": "wrong"}, {"test": receiver["registration_id"]}, None):
            with self.subTest(routes=routes), self.assertRaises(Hold):
                hub.plan(self.root, dict(self.job, notifications=routes))
        self.assertFalse(self.calls)

    def test_revoked_notice_target_stops_before_review(self):
        receiver = self.register_notifications("reviewer")["reviewer"]
        item = hub.plan(self.root, self.job)
        original = hub._Flow.review
        def revoke(flow, *args):
            target = {k: receiver[k] for k in ("project_id", "role", "registration_id")}
            connect.execute(flow.root, "revoke", target)
            return original(flow, *args)
        with patch.object(hub._Flow, "review", revoke), self.assertRaises(Hold):
            hub.run(self.root, self.job, item["approval"])
        self.assertEqual(len(self.calls), 3)
        with self.assertRaisesRegex(Hold, "notification_target_unverified"):
            hub.run(self.root, self.job, item["approval"], resume=True)
        self.assertEqual(len(self.calls), 3)

    def test_unknown_review_is_not_notified_as_collected(self):
        clients = self.register_notifications("reviewer", "thinking_partner")
        self.lose = "reviewer"
        for resume in (False, True):
            with self.assertRaises(Hold):
                self.start(resume)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len(connect.execute(self.root, "resume", clients["reviewer"])["pending"]), 1)
        self.assertFalse(connect.execute(self.root, "resume", clients["thinking_partner"])["pending"])

    def test_notification_capacity_and_expiry_precede_dispatch(self):
        self.register_notifications("reviewer")
        target = self.job["notifications"]["reviewer"]
        with self.assertRaisesRegex(Hold, "notification_target_unverified"):
            hub.plan(self.root, dict(self.job, expires_at=self.job["expires_at"] + 61))
        request = dict(project_id="sample", role="reviewer", registration_id=target)
        with self.assertRaisesRegex(Hold, "reserved_notice"):
            connect.execute(self.root, "notify", dict(request, notice_id="relay.forged"))
        for number in range(63):
            connect.execute(self.root, "notify", dict(request, notice_id="local-" + str(number)))
        with self.assertRaisesRegex(Hold, "notice_limit"):
            hub.plan(self.root, self.job)
        self.assertEqual(self.calls, [])

    def test_reconnect_does_not_redeliver_after_publication_interruption(self):
        receiver = self.register_notifications("hub")["hub"]
        original = hub._record
        def lose_receipt(fd, name, value):
            if name == "notice-briefs":
                raise InterruptedError
            return original(fd, name, value)
        with patch.object(hub, "_record", lose_receipt), self.assertRaises(Hold):
            self.start()
        self.assertFalse(self.calls)
        notice, = connect.execute(self.root, "resume", receiver)["pending"]
        connect.execute(self.root, "ack", dict(receiver, notice_id=notice))
        self.assertTrue(self.start(True)["complete"])
        self.assertEqual(len(self.calls), 4)
        pending = connect.execute(self.root, "resume", receiver)["pending"]
        self.assertNotIn(notice, pending)
        self.assertEqual(len(pending), 2)

    def test_files(self):
        original = self.git("rev-parse", "HEAD")
        result = self.start()
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["observations"]), 4)
        self.assertEqual(self.start(True)["report_id"], result["report_id"])
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.git("rev-parse", "HEAD"), original)
        self.assertFalse((self.root / "feature.py").exists())
        with self.assertRaises(Hold):
            self.start()

    def test_worktree_and_second_review(self):
        self.revise = True
        self.job["mode"] = "worktree"
        result = self.start()
        self.assertEqual(result["revisions"], 2)
        self.assertEqual(len(self.calls), 6)
        self.assertFalse(result["merge_authorized"])
        self.assertTrue((self.root / ".thinkrelay/artifacts/flow-ticket/revision-1/submitted/.git").is_file())

    def test_reviewer_cannot_override_failure(self):
        self.checker.return_value["passed"] = False
        with self.assertRaisesRegex(Hold, "review_inconsistent"):
            self.start()
        self.assertFalse(hub.status(self.root, "ticket")["complete"])

    def test_unknown_does_not_resend(self):
        self.lose = "reviewer"
        with self.assertRaises(Hold):
            self.start()
        self.assertEqual(len(self.calls), 4)
        with self.assertRaises(Hold):
            self.start(True)
        self.assertEqual(len(self.calls), 4)

    def test_quota_stop_blocks_parallel_handoff_and_review_even_on_resume(self):
        self.opus_configuration()
        waiting = threading.Event()
        stopped = threading.Event()
        record = hub._record

        def on_record(fd, name, data):
            record(fd, name, data)
            if name == "hold-implementation":
                stopped.set()

        def exchange(item, prompt, check, authorize):
            if item["role"] == "implementation":
                self.assertTrue(waiting.wait(5))
                raise Hold("claude_limit_reached", "claude")
            if item["role"] == "test":
                waiting.set()
                self.assertTrue(stopped.wait(5))
            return self.exchange(item, prompt, check, authorize)

        with patch.object(hub, "_record", on_record), patch.object(isolation, "exchange", exchange):
            with self.assertRaises(Hold):
                self.start()
            with self.assertRaises(Hold):
                self.start(True)
        state = hub.status(self.root, "ticket")
        self.assertEqual(state["holds"], {"implementation": "claude_limit_reached", "test": "worker_held"})
        self.assertFalse(state["complete"])
        self.assertEqual(self.calls, ["flow-ticket-briefs"])
        for role in ("implementation", "test"):
            self.assertEqual(adapter.status(self.root, "flow-ticket-" + role)["status"], "not_sent")

    def test_peer_cannot_record_hold_between_final_check_and_handoff(self):
        self.opus_configuration()
        checked, stopping = threading.Event(), threading.Event()
        worker = threading.local()
        lock = threading.Lock()
        order = []
        recheck, create, record = hub._Flow.recheck_plan, adapter._create, hub._record

        class TrackedLock:
            def __enter__(self):
                if getattr(worker, "stopping", False):
                    stopping.set()
                lock.acquire()

            def __exit__(self, *args):
                lock.release()

        def final_check(flow):
            recheck(flow)
            if getattr(worker, "sending", False):
                self.assertTrue(lock.locked())
                checked.set()
                self.assertTrue(stopping.wait(5))

        def on_create(fd, name, data, *args, **kwargs):
            create(fd, name, data, *args, **kwargs)
            if name == "intent" and getattr(worker, "sending", False):
                self.assertTrue(lock.locked())
                order.append("intent")

        def on_record(fd, name, data):
            record(fd, name, data)
            if name == "hold-implementation":
                self.assertTrue(lock.locked())
                order.append("hold")
                stopping.set()

        def handoff():
            self.assertTrue(lock.locked())
            order.append("handoff")

        def exchange(item, prompt, check, authorize):
            if item["role"] == "implementation":
                self.assertTrue(checked.wait(5))
                worker.stopping = True
                raise Hold("claude_limit_reached", "claude")
            if item["role"] == "test":
                worker.sending = True
                authorize(handoff)
                raise Hold("interrupted", "test")
            return self.exchange(item, prompt, check, authorize)

        with (patch.object(hub._Flow, "recheck_plan", final_check),
              patch.object(adapter, "_create", on_create), patch.object(hub, "_record", on_record),
              patch.object(isolation, "exchange", exchange), patch.object(hub, "Lock", TrackedLock)):
            with self.assertRaises(Hold):
                self.start()
        self.assertEqual(order, ["intent", "handoff", "hold"])
        self.assertEqual(adapter.status(self.root, "flow-ticket-test")["status"], "unknown")

    def test_exhaustion_after_reviewer_handoff_stays_unknown_without_resend(self):
        self.opus_configuration()

        def exchange(item, prompt, check, authorize):
            if item["role"] == "reviewer":
                authorize()
                self.calls.append(item["run_id"])
                raise Hold("codex_limit_reached", "codex")
            return self.exchange(item, prompt, check, authorize)

        with patch.object(isolation, "exchange", exchange):
            with self.assertRaisesRegex(Hold, "codex_limit_reached"):
                self.start()
            with self.assertRaises(Hold):
                self.start(True)
        state = hub.status(self.root, "ticket")
        self.assertEqual(state["holds"], {"review-0": "codex_limit_reached"})
        self.assertFalse(state["complete"])
        self.assertEqual(adapter.status(self.root, "flow-ticket-review-0")["status"], "unknown")
        self.assertEqual(len(self.calls), 4)

    def test_login_change_during_review_requires_reconciliation_not_resend(self):
        def exchange(item, prompt, check, authorize):
            if item["role"] == "reviewer":
                authorize()
                self.calls.append(item["run_id"])
                raise Hold("login_changed", "adapter." + item["adapter"])
            return self.exchange(item, prompt, check, authorize)

        with patch.object(isolation, "exchange", exchange):
            with self.assertRaisesRegex(Hold, "login_changed"):
                self.start()
            with self.assertRaises(Hold):
                self.start(True)
        state = hub.status(self.root, "ticket")
        self.assertEqual(state["holds"], {"review-0": "login_changed"})
        self.assertEqual(state["unconfirmed"], ["review-0"])
        self.assertEqual(len(state["checkpoints"]), 3)
        self.assertEqual(state["recovery"]["next_action"], "reconcile_original")
        self.assertTrue(state["recovery"]["requires_new_approval"])
        self.assertFalse(state["recovery"]["retry"] or state["recovery"]["launch_authorized"])
        self.assertEqual(len(self.calls), 4)

    def test_same_session_cannot_complete(self):
        self.share = True
        with self.assertRaises(Hold):
            self.start()
        self.assertNotIn("flow-ticket-review-0", self.calls)

    def test_restart_at_review(self):
        with patch.object(hub._Flow, "review", side_effect=InterruptedError):
            with self.assertRaises(Hold):
                self.start()
        self.assertEqual(len(self.calls), 3)
        self.assertTrue(self.start(True)["complete"])
        self.assertEqual(len(self.calls), 4)

    def test_stop_survives_restart(self):
        with patch.object(hub._Flow, "review", side_effect=InterruptedError):
            with self.assertRaises(Hold):
                self.start()
        self.assertTrue(hub.status(self.root, "ticket", stop=True)["revoked"])
        with self.assertRaises(Hold):
            self.start(True)
        self.assertEqual(len(self.calls), 3)

    def test_partial_receipts_are_checked_against_the_original_run(self):
        with patch.object(hub._Flow, "review", side_effect=InterruptedError):
            with self.assertRaises(Hold):
                self.start()
        area = self.root / ".thinkrelay/artifacts/flow-ticket"
        done = area / "done-briefs"
        original = done.read_bytes()
        self.assertEqual(hub.status(self.root, "ticket")["unconfirmed"], [])
        for data in (b"", b"{", b"{}", (area / "done-test").read_bytes()):
            done.write_bytes(data)
            result = hub.status(self.root, "ticket")
            self.assertEqual(result["unconfirmed"], ["briefs"])
            self.assertEqual(result["checkpoints"], ["done-implementation", "done-test"])
            with self.assertRaises(Hold):
                self.start(True)
        done.write_bytes(original)
        (self.root / ".thinkrelay/sessions/run-flow-ticket-briefs/artifact").write_bytes(b"changed")
        self.assertEqual(hub.status(self.root, "ticket")["unconfirmed"], ["briefs"])
        self.assertEqual(len(self.calls), 3)

    def test_no_approval_or_bad_path(self):
        with self.assertRaises(Hold):
            hub.run(self.root, self.job, "wrong")
        for path in ("x/../foo.py", ".git/config", "test_feature.py"):
            self.job["files"]["implementation"] = path
            with self.assertRaises(Hold):
                hub.plan(self.root, self.job)
        self.assertEqual(self.calls, [])

    def test_restart_after_correction_does_not_replace_review(self):
        self.revise = True
        with patch.object(hub.hub_ledger, "confirm", side_effect=InterruptedError):
            with self.assertRaises(Hold):
                self.start()
        self.assertEqual(len(self.calls), 6)
        self.assertEqual(self.start(True)["revisions"], 2)
        self.assertEqual(len(self.calls), 6)

    def test_damaged_final_receipt_is_not_success(self):
        self.start()
        path = self.root / ".thinkrelay/artifacts/flow-ticket/report"
        report = json.loads(path.read_bytes())
        report["snapshot"]["target_sha"] = "b" * 40
        path.write_text(json.dumps(report))
        with self.assertRaises(Hold):
            hub.status(self.root, "ticket")

    def test_parent_exit_after_collection(self):
        import os
        pid = os.fork()
        if not pid:
            try:
                with patch.object(hub._Flow, "review", side_effect=lambda *_: os._exit(73)):
                    self.start()
            finally:
                os._exit(74)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 73)
        self.assertFalse(hub.status(self.root, "ticket")["complete"])
        self.assertTrue(self.start(True)["complete"])
        self.assertEqual(self.calls, ["flow-ticket-review-0"])

    def test_modified_saved_plan_is_never_reported_as_success(self):
        self.start()
        path = self.root / ".thinkrelay/artifacts/flow-ticket/plan"
        data = json.loads(path.read_bytes())
        data["goal_sha256"] = "f" * 64
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(Hold, "plan_changed"):
            hub.status(self.root, "ticket")

    def test_revocation_immediately_before_final_gate(self):
        from contextlib import contextmanager
        original = hub._finalization

        @contextmanager
        def stop_first(fd):
            with patch.object(hub, "_finalization", original):
                self.assertTrue(hub.status(self.root, "ticket", stop=True)["revoked"])
            with original(fd):
                yield

        with patch.object(hub, "_finalization", stop_first), patch.object(hub.hub_ledger, "confirm") as confirm:
            with self.assertRaisesRegex(Hold, "withdrawn"):
                self.start()
            confirm.assert_not_called()
        self.assertFalse(hub.status(self.root, "ticket")["complete"])

    def test_revocation_serialized_after_final_gate(self):
        from concurrent.futures import ThreadPoolExecutor
        original = hub.hub_ledger.confirm
        entered = threading.Event()

        def stop():
            entered.set()
            return hub.status(self.root, "ticket", stop=True)

        def confirm(*args):
            self.stop_request = pool.submit(stop)
            self.assertTrue(entered.wait(5))
            self.assertFalse(self.stop_request.done())
            return original(*args)

        with ThreadPoolExecutor(1) as pool, patch.object(hub.hub_ledger, "confirm", confirm):
            result = self.start()
            state = self.stop_request.result(timeout=5)
            self.assertFalse(state["revoked"])
            self.assertEqual(result["report_id"], state["report_id"])

    def test_opus_workers_and_separate_codex_review(self):
        self.opus_configuration("xhigh")
        checked = hub.check(self.root)
        self.assertEqual(checked["runtime"], "not_checked")
        self.assertFalse(checked["launch_authorized"])
        self.assertEqual(checked["roles"]["hub"]["selection"], "task")
        self.stub.assert_not_called()
        result = self.start()
        self.assertTrue(result["complete"])
        self.assertEqual(len(self.calls), 4)
        for key, row in result["observations"].items():
            reviewer = key == "review-0"
            self.assertEqual(row["scope"], "thread" if reviewer else "request")
            self.assertEqual(row["observed"], dict(
                vendor="OpenAI" if reviewer else "Anthropic",
                model="gpt-6.3-astra" if reviewer else "claude-opus-5-6",
                effort="xhigh" if key == "briefs" else "high"))

    @staticmethod
    def missing_claude_usage_state(name):
        if name == "claude-code":
            raise Hold("claude_extra_usage_unverified", "adapter.claude-code")
        return "f" * 64

    def test_lost_claude_evidence_prevents_codex_review_start(self):
        self.opus_configuration()

        def after_checks(*args):
            self.stub.side_effect = self.missing_claude_usage_state
            return dict(passed=True, protocol="v1")

        self.checker.side_effect = after_checks
        with self.assertRaisesRegex(Hold, "claude_extra_usage_unverified"):
            self.start()
        self.assertEqual(len(self.calls), 3)
        self.assertFalse((self.root / ".thinkrelay/sessions/run-flow-ticket-review-0").exists())
        self.assertFalse(hub.status(self.root, "ticket")["complete"])

    def test_lost_claude_evidence_during_codex_preflight_blocks_intent(self):
        self.opus_configuration()

        def change_during_preflight(item, prompt, check, authorize):
            if item["role"] == "reviewer":
                self.stub.side_effect = self.missing_claude_usage_state
            return self.exchange(item, prompt, check, authorize)

        with patch.object(isolation, "exchange", change_during_preflight):
            with self.assertRaisesRegex(Hold, "claude_extra_usage_unverified"):
                self.start()
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(adapter.status(self.root, "flow-ticket-review-0")["status"], "not_sent")
        self.assertFalse(hub.status(self.root, "ticket")["complete"])

    def test_static_checks_precede_all_account_lookups(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from thinkrelay import cli

        self.opus_configuration()
        base = self.config.read_text()
        for role, override, reason, field in (
            ("test", 'model="claude-opus-private"', "unsupported_claude_model", "model"),
            ("implementation", 'model="opus"', "unsupported_claude_model", "model"),
            ("implementation", 'effort="extreme"', "invalid_effort", "effort"),
            ("reviewer", 'model="claude-sonnet-5-6"', "unsupported_codex_model", "model"),
            ("reviewer", 'effort="max"', "unsupported_effort", "effort"),
            ("reviewer", 'minimum_observation="request"', "unsupported_observation",
             "minimum_observation"),
        ):
            with self.subTest(role=role, field=field):
                self.config.write_text(base + f"\n[tasks.{role}]\n{override}\n")
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(cli.main(["hub", "check"]), 2)
                report = json.loads(output.getvalue())
                self.assertEqual(report["reason"], reason)
                self.assertEqual(report["evidence"], [f"task.{role}.{field}"])
                self.assertNotIn("private", output.getvalue())
                with self.assertRaisesRegex(Hold, reason):
                    hub.plan(self.root, self.job)
                with self.assertRaisesRegex(Hold, reason):
                    hub.run(self.root, self.job, "not-an-approval")
        self.stub.assert_not_called()
        self.assertFalse(self.calls)
        for area in ("sessions", "artifacts"):
            self.assertEqual(list((self.root / ".thinkrelay" / area).iterdir()), [])

    def test_dynamic_rejection_has_no_send_intent(self):
        self.opus_configuration()

        def deny(*args):
            raise Hold("claude_effort_unverified", "claude")

        with patch.object(isolation, "exchange", deny):
            with self.assertRaisesRegex(Hold, "claude_effort_unverified"):
                self.start()
        state = adapter.status(self.root, "flow-ticket-briefs")
        self.assertEqual(state["status"], "not_sent")
        self.assertFalse((self.root / ".thinkrelay/sessions/run-flow-ticket-briefs/intent").exists())
        with self.assertRaises(Hold):
            self.start(True)
        self.assertFalse(self.calls)

    def test_exit_after_intent_never_replays_or_restores_authority(self):
        import os
        self.opus_configuration()

        def crash(item, prompt, check, authorize):
            authorize()
            os._exit(71)

        pid = os.fork()
        if not pid:
            try:
                with patch.object(isolation, "exchange", crash):
                    self.start()
            finally:
                os._exit(72)
        _, code = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(code), 71)
        name = "flow-ticket-briefs"
        intent = self.root / ".thinkrelay/sessions" / ("run-" + name) / "intent"
        initial = intent.read_bytes()
        for _ in range(2):
            self.assertEqual(hub.status(self.root, "ticket")["unconfirmed"], ["briefs"])
            with self.assertRaises(Hold):
                self.start(True)
            self.assertEqual(adapter.status(self.root, name)["status"], "unknown")
        self.assertTrue(hub.status(self.root, "ticket", stop=True)["revoked"])
        with self.assertRaises(Hold):
            self.start(True)
        self.assertFalse(self.calls)
        self.assertFalse(hub.status(self.root, "ticket")["complete"])
        self.assertEqual(intent.read_bytes(), initial)
