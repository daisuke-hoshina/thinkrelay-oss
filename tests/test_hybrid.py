"""Synthetic project, receiving client and plan. No real sessions or credentials."""

import json
import os
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import test_adapter
import thinkrelay
from thinkrelay import adapter, connect, hub, native_runtime
from thinkrelay.validation import Hold


class Hybrid(test_adapter.Prepared):
    def setUp(self):
        super().setUp()
        self.role = dict(project_id="sample", role="hub")
        self.proof = dict(session_id="fixture-client", key=secrets.token_hex(32))
        self.plan = dict(self.role, **self.proof, expires_at=int(time.time()) + 600)
        self.store = self.root / ".thinkrelay/sessions/connect.json"

    def cli(self, args, request, code=0):
        env = dict(self.env, HOME=str(self.home),
                   PYTHONPATH=str(Path(thinkrelay.__file__).resolve().parents[1]))
        result = subprocess.run([sys.executable, "-BPS", "-m", "thinkrelay", *args], cwd=self.root,
                                env=env, input=json.dumps(request), text=True, capture_output=True,
                                timeout=10)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertFalse(result.stderr)
        for private in (*self.proof.values(), str(self.root), str(self.home)):
            self.assertNotIn(private, result.stdout)
        return json.loads(result.stdout)

    def register(self):
        before = connect.execute(self.root, "plan", self.plan)
        request = dict(self.plan, approval=before["approval"])
        result = connect.execute(self.root, "register", request)
        self.target = dict(self.role, registration_id=result["registration_id"])
        self.receiver = dict(self.target, **self.proof)
        return request

    def test_independent_clients_and_reconnect(self):
        invitation = self.cli(["connect", "plan"], self.plan)
        self.assertFalse(self.store.exists())
        self.assertFalse(invitation["launch_authorized"])
        registered = self.cli(["connect", "register"], dict(self.plan, approval=invitation["approval"]))
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o600)
        for private in self.proof.values():
            self.assertNotIn(private, self.store.read_text())
        target = dict(self.role, registration_id=registered["registration_id"])
        recipient = dict(target, **self.proof)
        notice = dict(target, notice_id="event1")
        self.assertFalse(self.cli(["connect", "notify"], notice)["duplicate"])
        self.assertTrue(self.cli(["connect", "notify"], notice)["duplicate"])
        for verb in ("wait", "resume"):
            request = dict(recipient, seconds=1) if verb == "wait" else recipient
            received = self.cli(["connect", verb], request)
            self.assertEqual(received["pending"], ["event1"])
            self.assertFalse(received["external_identity_verified"] or received["launch_authorized"])
        ack = dict(notice, **self.proof)
        self.assertFalse(self.cli(["connect", "ack"], ack)["duplicate"])
        self.assertTrue(self.cli(["connect", "ack"], ack)["duplicate"])
        self.assertEqual(self.cli(["connect", "resume"], recipient)["pending"], [])
        self.assertTrue(self.cli(["connect", "notify"], notice)["duplicate"])
        status = self.cli(["connect", "status"], self.role)
        self.assertEqual((status["acknowledged"], status["pending"]), (1, 0))
        self.cli(["connect", "revoke"], target)
        self.cli(["connect", "resume"], recipient, 2)

    def test_wait_rechecks_after_notification_and_revocation(self):
        self.register()
        request = dict(self.receiver, seconds=2)
        def notify(_):
            connect.execute(self.root, "notify", dict(self.target, notice_id="wake"))
        with patch.object(connect, "time", wraps=time) as clock:
            clock.sleep.side_effect = notify
            self.assertEqual(connect.execute(self.root, "wait", request)["pending"], ["wake"])
        connect.execute(self.root, "ack", dict(self.receiver, notice_id="wake"))
        def revoke(_):
            connect.execute(self.root, "revoke", self.target)
        with patch.object(connect, "time", wraps=time) as clock:
            clock.sleep.side_effect = revoke
            with self.assertRaisesRegex(Hold, "stale_registration"):
                connect.execute(self.root, "wait", request)

    def test_wait_from_a_second_process_and_concurrent_delivery(self):
        self.register()
        waiting = dict(self.receiver, seconds=5)
        target = dict(self.target, notice_id="n1")
        with ThreadPoolExecutor(max_workers=4) as workers:
            waiter = workers.submit(self.cli, ["connect", "wait"], waiting)
            time.sleep(0.25)
            posts = [workers.submit(self.cli, ["connect", "notify"], target) for _ in range(3)]
            self.assertEqual([t.result()["duplicate"] for t in posts].count(False), 1)
            self.assertEqual(waiter.result()["pending"], ["n1"])
        connect.execute(self.root, "ack", dict(self.receiver, notice_id="n1"))
        state = self.cli(["connect", "wait"], dict(self.receiver, seconds=1))
        self.assertEqual(state["status"], "timeout")
        self.assertEqual(state["pending"], [])

    def test_receiver_and_approval_binding(self):
        approval = connect.execute(self.root, "plan", self.plan)["approval"]
        with self.assertRaisesRegex(Hold, "registration_plan_changed"):
            connect.execute(self.root, "register", dict(self.plan, role="test", approval=approval))
        old = self.register()
        before = self.store.read_bytes()
        for change in (dict(key="0" * 64), dict(session_id="other"), dict(registration_id="old"),
                       dict(role="test"), dict(project_id="other"), dict(prompt="text")):
            with self.subTest(change=list(change)), self.assertRaises(Hold):
                connect.execute(self.root, "resume", dict(self.receiver, **change))
        with self.assertRaisesRegex(Hold, "session_in_use"):
            connect.execute(self.root, "plan", dict(self.plan, role="test"))
        with self.assertRaisesRegex(Hold, "unknown_notice"):
            connect.execute(self.root, "ack", dict(self.receiver, notice_id="event"))
        self.assertEqual(before, self.store.read_bytes())
        connect.execute(self.root, "revoke", self.target)
        with self.assertRaisesRegex(Hold, "registration_plan_changed"):
            connect.execute(self.root, "register", old)

    def test_expiry_config_changes_and_stop_preserve_revocation(self):
        self.register()
        with patch.object(connect.time, "time", return_value=self.plan["expires_at"]):
            with self.assertRaisesRegex(Hold, "registration_expired"):
                connect.execute(self.root, "resume", self.receiver)
        self.config.write_text(self.config.read_text().replace("medium", "high"))
        with self.assertRaisesRegex(Hold, "registration_plan_changed"):
            connect.execute(self.root, "notify", dict(self.target, notice_id="event"))
        (self.root / ".thinkrelay/state/STOP").touch()
        with self.assertRaisesRegex(Hold, "project_stopped"):
            connect.execute(self.root, "resume", self.receiver)
        self.assertEqual(connect.execute(self.root, "revoke", self.target)["status"], "revoked")

    def test_corrupt_or_linked_session_store_is_not_recreated(self):
        self.store.symlink_to(self.config)
        with self.assertRaises(Hold):
            connect.execute(self.root, "plan", self.plan)
        self.store.unlink()
        self.register()
        self.store.write_bytes(b"{}")
        with self.assertRaisesRegex(Hold, "invalid_registration_store"):
            connect.execute(self.root, "resume", self.receiver)
        self.assertEqual(self.store.read_bytes(), b"{}")

    def test_native_plans_do_not_access_accounts_or_grant_execution(self):
        hub_job = dict(request_id="sample", goal="synthetic private goal", mode="files",
                       files=dict(implementation="feature.py", test="test_feature.py"),
                       expires_at=self.job["expires_at"])
        for verb, request, count in (("hub", hub_job, 4), ("adapter", self.job, 1)):
            args = [verb, "plan", "--execution", "native"]
            result = self.cli(args, request, 2)
            self.assertEqual((result["decision"], result["execution"]), ("hold", "native"))
            self.assertEqual(len(result["profiles"]), count)
            self.assertTrue(result["requires_replan"])
            self.assertEqual(result["next_action"], "await_verified_runtime")
            policy = result["on_login_change"]
            self.assertEqual(policy["next_action"], "recheck_login_and_replan")
            self.assertTrue(policy["requires_replan"] and policy["requires_new_approval"])
            self.assertFalse(policy["retry"] or policy["launch_authorized"])
            self.assertNotIn("approval", result)
            self.assertFalse(result["launch_authorized"])
            self.assertNotIn("private", json.dumps(result))
            self.cli([*args, "--execution", "isolated"], request, 2)
            self.cli([verb, "run", "--execution", "native", "--approve", "unknown"], request, 2)
        self.assertEqual(self.stub.call_count, 0)
        with self.assertRaises(Hold):
            adapter.plan(self.root, self.job, execution="other")
        with self.assertRaises(Hold):
            hub.plan(self.root, dict(hub_job, expires_at=0), execution="native")

    def test_native_plan_points_to_inputs_without_reading_their_contents(self):
        (self.home / "AGENTS.md").write_text("private instruction")
        response = self.cli(["adapter", "plan", "--execution", "native"], self.job, 2)
        self.assertEqual(response["next_action"], "inspect_native_inputs")
        self.assertIn("instructions", response["profiles"]["implementation"]["inputs"])
        self.assertNotIn("private instruction", json.dumps(response))
        self.assertNotIn("approval", response)

    def test_probe_refuses_links_missing_binary_and_stopped_project(self):
        with self.assertRaises(Hold):
            native_runtime.probe(self.root, "codex")
        path = self.home / ".local/share/codex/0.180.0/bin/codex"
        path.parent.mkdir(parents=True)
        path.symlink_to(self.config)
        with self.assertRaisesRegex(Hold, "native_wrong_cli"):
            native_runtime.probe(self.root, "codex")
        (self.root / ".thinkrelay/state/STOP").touch()
        with self.assertRaisesRegex(Hold, "project_stopped"):
            native_runtime.probe(self.root, "codex")

    def test_codex_never_starts_thread_with_unverified_inputs(self):
        with patch("thinkrelay.codex_adapter._client") as client, patch.object(
                native_runtime, "_HOME", self.home):
            server = client.return_value.__enter__.return_value
            server.call.side_effect = [{}, {"config": {"mcp_servers": {"unknown": {}}}}, {}]
            with self.assertRaisesRegex(Hold, "native_config_changed"):
                native_runtime._codex()
            self.assertEqual([c.args[0] for c in server.call.call_args_list],
                             ["initialize", "config/read", "hooks/list"])

    def test_native_pre_thread_rechecks_the_filesystem_and_hooks(self):
        state = dict(config={}, layers=[])
        hooks = dict(data=[dict(cwd=str(self.root), hooks=[], warnings=[], errors=[])])
        skills = self.home / ".codex/skills"
        skills.mkdir(parents=True)
        (skills / "builtin").write_text("v1")
        with patch.multiple(native_runtime, _HOME=self.home, _JOB=self.root,
                            _CONFIG=adapter.digest(adapter.encode({})),
                            _LAYERS=adapter.digest(adapter.encode([])),
                            _SKILLS=native_runtime._skills(skills)):
            native_runtime._before_thread(state, hooks)
            with self.assertRaisesRegex(Hold, "native_hooks_unverified"):
                native_runtime._before_thread(state, dict(data=[]))
            (skills / "builtin").write_text("v2")
            with self.assertRaisesRegex(Hold, "native_extensions_unverified"):
                native_runtime._before_thread(state, hooks)
            (skills / "builtin").write_text("v1")
            (skills.parent / "plugins").mkdir()
            with self.assertRaisesRegex(Hold, "native_extensions_unverified"):
                native_runtime._before_thread(state, hooks)

    def test_native_command_never_mounts_home_project_or_login(self):
        for name in ("codex", "claude-code"):
            args = native_runtime._command(name, 99)
            self.assertIn("--unshare-all", args)
            self.assertNotIn("--share-net", args)
            self.assertIn("/proc/self/fd/99", args)
            for value in (str(self.home), str(self.root), "auth.json", ".credentials.json",
                          "--startup-oauth", "turn/start"):
                self.assertNotIn(value, " ".join(args))

    def test_separation_uses_one_generated_file_and_detects_writes(self):
        for tool in ("codex", "claude-code"):
            seen = []
            def check(tool, fd, mode, fixture_fd):
                self.assertEqual((fd, mode), (99, "separation"))
                self.assertEqual(os.pread(fixture_fd, 100, 0), b"{}")
                seen.append(os.fstat(fixture_fd).st_ino)
                args = native_runtime._command(tool, fd, mode=mode, fixture_fd=fixture_fd)
                index = args.index(f"/proc/self/fd/{fixture_fd}")
                self.assertEqual(args[index-1], "--ro-bind")
                self.assertEqual(args[index+1], "/home/lab/" + native_runtime.CLI[tool][1])
                self.assertNotIn("--share-net", args)
                self.assertNotIn(str(self.home), " ".join(args))
            with patch.object(native_runtime, "_run", check):
                native_runtime._separation(tool, 99)
            self.assertEqual(len(seen), 2)
            self.assertEqual(len(set(seen)), 1)
        def change(tool, fd, mode, fixture_fd):
            Path(os.readlink(f"/proc/self/fd/{fixture_fd}")).write_bytes(b"modified")
        with patch.object(native_runtime, "_run", change), self.assertRaisesRegex(Hold, "native_fixture_changed"):
            native_runtime._separation("codex", 99)

    def test_codex_peer_rejects_a_different_thread_or_directory(self):
        initial = dict(id="first", cwd="/job", turns=[], ephemeral=True)
        started = dict(approvalPolicy="never", sandbox={"type": "readOnly"}, modelProvider="openai",
                       instructionSources=[], thread=initial)
        for change in ({"cwd": "/wrong"}, {"id": "other"}, {"ephemeral": False}, {"turns": [1]}):
            with self.subTest(change=change), patch("thinkrelay.codex_adapter._client") as client, \
                    patch.object(native_runtime, "_HOME", self.home), \
                    patch.object(native_runtime, "_peer"), patch.object(native_runtime, "_before_thread"):
                server = client.return_value.__enter__.return_value
                server.thread = None
                server.call.side_effect = [{}, {}, {}, started, {"thread": dict(initial, **change)}]
                with self.assertRaisesRegex(Hold, "native_unverified_peer"):
                    native_runtime._codex(observe=True, fixture=True)
                self.assertEqual(server.call.call_args.args[0], "thread/read")

    def test_delivery_refuses_lost_peer_and_unconfirmed_revocation(self):
        with patch.object(native_runtime, "_JOB", self.root), patch.object(native_runtime, "_peer") as verify:
            verify.side_effect = Hold("native_unverified_peer", "native")
            with self.assertRaisesRegex(Hold, "native_unverified_peer"):
                native_runtime._delivery("claude-code", object(), "session", "sample", self.fail)
            self.assertFalse(self.store.exists())
            verify.side_effect = None
            original = connect.execute
            def lost_revoke(root, action, args):
                if action == "revoke":
                    return dict(status="revoked", launch_authorized=False, external_identity_verified=False)
                return original(root, action, args)
            with patch.object(connect, "execute", lost_revoke), self.assertRaisesRegex(
                    Hold, "native_delivery_unverified"):
                native_runtime._delivery("claude-code", object(), "session", "sample", lambda: None)
            self.assertEqual(original(self.root, "status", self.role)["acknowledged"], 1)

    def test_session_switch_blocks_registration_notification_or_receipt(self):
        original = connect.execute
        for stage, pending in (("plan", None), ("register", 0), ("resume", 1)):
            calls = []
            def perform(root, action, args):
                calls.append(action)
                return original(root, action, args)
            def verify():
                if calls and calls[-1] == stage:
                    raise Hold("native_unverified_peer", "native")
            with self.subTest(stage=stage), patch.object(native_runtime, "_JOB", self.root), \
                    patch.object(native_runtime, "_peer"), patch.object(connect, "execute", perform), \
                    self.assertRaisesRegex(Hold, "native_unverified_peer"):
                native_runtime._delivery("claude-code", object(), "session", "sample", verify)
            self.assertEqual(calls[-1], stage)
            self.assertNotIn("ack", calls)
            current = original(self.root, "status", self.role)
            if pending is None:
                self.assertEqual(current["status"], "unregistered")
            else:
                self.assertEqual((current["pending"], current["acknowledged"]), (pending, 0))
                original(self.root, "revoke", dict(self.role, registration_id=current["registration_id"]))

    def test_delivery_is_confined_to_connect_probe(self):
        for args in (["native", "probe", "--check-delivery"], ["connect", "probe", "--check-separation"],
                     ["connect", "probe", "--check-delivery", "--check-delivery"]):
            self.cli([*args, "--adapter", "codex"], {}, 2)
        self.assertFalse(self.store.exists())
        args = native_runtime._command("codex", 99, mode="delivery")
        self.assertEqual(args[args.index("/job")-1], "--dir")
        self.assertIn("--unshare-all", args)
        self.assertNotIn("--share-net", args)
        for value in (str(self.home), str(self.root), "auth.json", ".credentials.json"):
            self.assertNotIn(value, " ".join(args))

    def test_claude_peer_requires_session_and_pid_from_control_pipe(self):
        session = "fixture-session"
        response = dict(type="control_response", response=dict(request_id="probe", subtype="success",
                        response=dict(pid=101, claude_code_version="2.1.358")))
        for sid, pid in ((None, 101), ("other", 101), (session, 102)):
            messages = [response] if sid is None else [
                dict(type="system", subtype="ui_invalidate", session_id=sid), response]
            with self.subTest(sid=sid, pid=pid), patch("thinkrelay.claude_adapter._client") as client, \
                    patch("thinkrelay.claude_adapter._events", return_value=iter(messages)), \
                    patch("thinkrelay.claude_adapter._send"), patch("uuid.uuid4", return_value=session):
                client.return_value.__enter__.return_value.pid = pid
                with self.assertRaisesRegex(Hold, "native_unverified_peer"):
                    native_runtime._claude(observe=True)
        dead = Mock(pid=42)
        dead.poll.return_value = 0
        with self.assertRaisesRegex(Hold, "native_unverified_peer"):
            native_runtime._peer(dead, "codex")
