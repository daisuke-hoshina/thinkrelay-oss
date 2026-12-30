"""Isolated checkouts and substitute processes. No vendor app, login or remote."""

from concurrent.futures import ThreadPoolExecutor
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import time
from unittest.mock import patch

import test_adapter
from thinkrelay import connect, mailbox, manual, manual_approval, manual_session, session_setup
from thinkrelay.manual_guide import INSTRUCTIONS
from thinkrelay.project import setup
from thinkrelay.session_check import check_session
from thinkrelay.validation import Hold


class Setup(test_adapter.Prepared):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID="synthetic-tp",
                                    CODEX_SESSION_ID="synthetic-tp", THINKRELAY_LANG=""))
        self.store = self.root / ".thinkrelay/sessions"
        self.registry = self.store / "connect.json"
        self.proc = self.home / "claude"
        self.proc.symlink_to("/usr/bin/sleep")

    def step(self, action="prepare", reason=None, **opts):
        result = session_setup.manage(self.root, action, **opts)
        self.assertFalse(result["launch_authorized"] or result["send_authorized"])
        self.assertNotIn("synthetic-tp", str(result))
        if reason:
            self.assertEqual(result["reason"], reason, result)
        return result

    def prepare(self, **opts):
        result = self.step(reason="create", **opts)
        self.folder = Path(result["hub_folder"])
        self.invite = self.invitation()
        return result

    def invitation(self):
        tp = json.loads(self.registry.read_bytes())["data"]["roles"]["thinking_partner"]
        return session_setup._invite("sample", tp["id"])

    def hub(self, *args, text="", room="fixture", invite=None, root=None):
        return manual.participant(root or self.root, "sample", invite or self.invite,
                                  room, args, StringIO(text))

    def start(self, *, approval=True):
        child = subprocess.Popen([self.proc, "120"])
        self.addCleanup(child.wait, timeout=5)
        self.addCleanup(child.terminate)
        parent = manual_session.process(child.pid)
        self.assertEqual(parent["name"], "claude")
        self.enterContext(patch.object(manual_session, "claude_parent", return_value=parent))
        args = ["start", "--tp-approval"] if approval else ["start"]
        self.assertEqual(self.hub(*args)["status"], "hub_ready")
        self.step("status", "accept_required")
        return child

    def paired(self):
        self.prepare(tp_approval=True)
        child = self.start()
        report = self.step("accept", "reuse_connection")
        self.assertEqual(report["lifetime"], "hub_session")
        self.assertTrue(report["tp_approval"])
        return child

    def test_new_reuse_locale_and_private_files(self):
        self.step("status", "prepare_required")
        self.step("reconnect", "no_previous_session")
        self.assertEqual(list(self.store.iterdir()), [])
        result = self.prepare(conversation_lang="ja", tp_approval=True)
        prompt = result["hub_prompt"]
        self.assertIn("個別に承認", prompt["text"])
        self.assertNotIn("sample", prompt["text"])
        self.assertIn(prompt["text"], (self.folder / "START.md").read_text())
        self.assertEqual((self.folder / "CLAUDE.md").read_text(), INSTRUCTIONS)
        self.assertEqual((Path(__file__).parents[1] / "examples/manual/CLAUDE.md").read_text(), INSTRUCTIONS)
        self.assertTrue(json.loads((self.folder / ".claude/settings.json").read_bytes())["disableAllHooks"])
        before = self.registry.read_bytes()
        stamp = (self.folder / "relay").stat()
        for op in ("status", "prepare", "reconnect"):
            reuse = self.step(op, "reuse_invitation")
            self.assertEqual(reuse["hub_prompt"], prompt)
            self.assertEqual(reuse["hub_folder"], str(self.folder))
        self.assertEqual(stamp.st_ino, (self.folder / "relay").stat().st_ino)
        self.assertEqual(before, self.registry.read_bytes())
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        key = (self.store / ("partner-" + self.invite)).read_bytes()
        for file in self.folder.rglob("*"):
            if file.is_file():
                self.assertNotIn(key, file.read_bytes())
        self.assertNotIn(key, before)
        self.assertNotIn(b"synthetic-tp", before)

    def test_preflight_ownership_binding_stop_and_policy(self):
        self.step(project_id="other", reason="project_mismatch")
        with patch.dict(os.environ, CODEX_THREAD_ID="", CODEX_SESSION_ID=""):
            self.step(reason="tp_session_required")
        self.assertFalse(self.registry.exists())
        self.prepare()
        before = self.registry.read_bytes()
        with patch.dict(os.environ, CODEX_SESSION_ID="different"):
            self.step(reason="owner_mismatch")
        with patch.dict(os.environ, CODEX_SESSION_ID="different", CODEX_THREAD_ID="different"):
            self.step("reconnect", "owner_mismatch")
        self.config.write_text(self.config.read_text().replace("model-1", "model-2"))
        self.step("reconnect", "registration_plan_changed")
        (self.root / ".thinkrelay/state/STOP").touch()
        self.step("prepare", "project_stopped")
        self.assertEqual(before, self.registry.read_bytes())

    def test_concurrent_first_setup_publishes_once(self):
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.step, ["prepare", "prepare"]))
        self.assertCountEqual([x["reason"] for x in results], ["create", "reuse_invitation"])
        self.assertEqual(results[0]["hub_folder"], results[1]["hub_folder"])
        self.assertEqual(len(list(self.home.glob("ThinkRelay-Hub-*"))), 1)

    def test_other_pid_namespace_never_replaces_hub_even_if_pid_disappears(self):
        child = self.paired()
        before = self.registry.read_bytes()
        parent = manual_session.process(child.pid)
        self.assertTrue(manual_session.alive(parent))
        with patch.object(manual_session, "_view", return_value=[0, 0]), \
                patch.object(os, "pidfd_open", create=True, side_effect=AssertionError):
            self.assertFalse(manual_session.alive(parent))
            self.assertFalse(manual_session.ended(parent))
            report = check_session(self.root, "sample")
            self.assertEqual((report["connection"], report["decision"]), ("unknown", "hold"))
            self.assertEqual(report["reason"], "hub_process_unverified")
            self.assertIn("PID", report["advice"])
            self.assertFalse(report["launch_authorized"] or report["send_authorized"])
            for action in ("prepare", "reconnect", "status", "accept"):
                self.step(action, "hub_process_unverified")
        self.assertIsNone(child.poll())
        self.assertEqual(before, self.registry.read_bytes())
        self.assertEqual(self.step("status", "reuse_connection")["hub_folder"], str(self.folder))
        self.assertEqual(check_session(self.root, "sample")["connection"], "paired")

    def test_hidden_proc_and_unavailable_pidfd_do_not_prove_exit(self):
        child = self.paired()
        before = self.registry.read_bytes()
        original = Path.read_bytes
        def filtered(path):
            if path == Path("/proc") / str(child.pid) / "stat":
                raise FileNotFoundError
            return original(path)
        with patch.object(Path, "read_bytes", filtered):
            self.assertEqual(check_session(self.root, "sample")["reason"], "hub_process_unverified")
            self.step("reconnect", "hub_process_unverified")
            with patch.object(os, "pidfd_open", create=True, side_effect=PermissionError):
                self.step("reconnect", "hub_process_unverified")
        self.assertEqual(before, self.registry.read_bytes())
        self.assertIsNone(child.poll())
        self.step("status", "reuse_connection")

    def test_pre_namespace_anchor_requires_visible_evidence(self):
        child = self.paired()
        legacy = manual_session.process(child.pid)
        legacy.pop("pid_namespace")
        self.assertTrue(manual_session.alive(legacy))
        self.assertFalse(manual_session.ended(legacy))
        child.terminate()
        child.wait(timeout=5)
        self.assertFalse(manual_session.alive(legacy))
        self.assertFalse(manual_session.ended(legacy))

    def test_live_reuse_expiry_and_process_exit(self):
        child = self.paired()
        before = self.registry.read_bytes()
        with patch.object(connect.time, "time", return_value=time.time() + 90000):
            for action in ("prepare", "accept", "reconnect"):
                self.step(action, "reuse_connection")
        self.assertEqual(before, self.registry.read_bytes())
        with patch.object(manual_session, "process", return_value=None):
            self.step("reconnect", "hub_process_unverified")
        child.terminate()
        child.wait(timeout=5)
        self.step(reason="reconnect_required")
        new = self.step("reconnect", "replace_expired", lang="en")
        self.assertNotEqual(new["hub_folder"], str(self.folder))
        self.assertEqual(new["hub_prompt"]["text"], "Start listening as the Hub.")
        self.assertTrue(self.folder.exists())
        self.assertNotEqual(self.invite, self.invitation())
        with self.assertRaisesRegex(Hold, "partner_changed"):
            self.hub("start")
        self.step("reconnect", "reuse_invitation")

    def test_incomplete_accept_can_finish_without_second_join(self):
        self.prepare()
        self.start(approval=False)
        with patch.object(manual, "follow_session", side_effect=Hold("interrupted", "fixture")):
            self.step("accept", "interrupted")
        self.step("status", "accept_required")
        self.assertEqual(check_session(self.root, "sample")["reason"], "finish_pairing")
        self.assertFalse(self.step("accept", "reuse_connection")["tp_approval"])
        self.assertEqual(check_session(self.root, "sample")["reason"], "approval_not_enabled")
        with self.assertRaisesRegex(Hold, "different_hub_session"):
            self.hub("start", room="second")

    def test_uncollected_claim_prevents_replacement_after_exit(self):
        child = self.paired()
        owner = session_setup.partner(self.root, "sample")
        manual.exchange(self.root, owner, "request", "unresolved", text="private-text")
        self.hub("take", "unresolved")
        self.assertEqual(session_setup.partner(self.root, "sample"), owner)
        child.terminate()
        child.wait(timeout=5)
        before = self.registry.read_bytes()
        for action in ("reconnect", "prepare", "status"):
            result = self.step(action, "reconcile_first")
            self.assertEqual(result["outstanding"], 1)
            self.assertNotIn("private-text", str(result))
        self.assertEqual(before, self.registry.read_bytes())

    def test_notice_blocks_expired_invitation(self):
        self.prepare()
        target = dict(project_id="sample", role="thinking_partner")
        status = connect.execute(self.root, "status", target)
        connect.execute(self.root, "notify", dict(target, notice_id="old",
                                                 registration_id=status["registration_id"]))
        with patch.object(connect.time, "time", return_value=time.time() + 90000):
            self.step("reconnect", "reconcile_first")

    def test_revoke_or_modified_workspace_never_replaced(self):
        self.paired()
        (self.folder / "START.md").write_text("changed")
        self.step("reconnect", "workspace_changed")
        target = dict(project_id="sample", role="hub")
        status = connect.execute(self.root, "status", target)
        connect.execute(self.root, "revoke", dict(target, registration_id=status["registration_id"]))
        self.step("reconnect", "registration_changed")

    def test_inert_folder_after_interrupted_publication(self):
        with patch.object(connect, "_save", side_effect=OSError()):
            self.assertEqual(self.step()["decision"], "hold")
        self.assertFalse(self.registry.exists())
        old, = self.home.glob("ThinkRelay-Hub-*")
        self.prepare()
        self.assertNotEqual(old, self.folder)
        result = subprocess.run([old / "relay", "start"], cwd=old, timeout=5, capture_output=True,
                                env={"CLAUDE_CODE_SESSION_ID": "unused"})
        self.assertEqual(json.loads(result.stdout)["reason"], "partner_changed")

    def test_two_checkouts_same_name_do_not_exchange_authority_or_messages(self):
        self.paired()
        first = session_setup.partner(self.root, "sample")
        other = self.root.parent / "other"
        self.git("init", "--template=", "-q", str(other), cwd=self.home)
        setup(other, project_id="sample")
        prepared = session_setup.manage(other, "prepare", tp_approval=True)
        self.assertNotEqual(prepared["hub_folder"], str(self.folder))
        with self.assertRaisesRegex(Hold, "partner_changed"):
            self.hub("start", root=other)
        with patch.object(self, "root", other), patch.object(self, "registry", other / ".thinkrelay/sessions/connect.json"):
            second_invite = self.invitation()
        self.hub("start", "--tp-approval", root=other, invite=second_invite, room="other")
        self.assertEqual(session_setup.manage(other, "accept")["state"], "connected")
        second = session_setup.partner(other, "sample")
        self.assertNotEqual(first["pair_id"], second["pair_id"])
        with self.assertRaises(Hold):
            mailbox.execute(other, "status", first)
        rid, text = "same-id", "private-data"
        proposal = manual_approval.proposal(first, rid, text, expires_at=int(time.time()) + 60)
        with self.assertRaisesRegex(Hold, "decision_mismatch"):
            manual_approval.submit(other, second, rid, text, approved=proposal, decision_id="one")
        directory = os.open(self.store, os.O_DIRECTORY | os.O_RDONLY)
        try:
            with manual_session.listener(directory, "manual-" + self.invite + ".json"):
                self.assertEqual(check_session(self.root, "sample")["reason"], "ready_for_approval")
                manual_approval.submit(self.root, first, rid, text, approved=proposal, decision_id="one")
        finally:
            os.close(directory)
        self.assertEqual(manual.exchange(other, second, "status")["requests"], {})
        manual.exchange(other, second, "request", rid, text="other-data")
        self.assertEqual(self.hub("take", rid)["text"], text)
        self.assertTrue(self.hub("ack", rid)["owner_approval"]["delegate_once"])
        self.hub("reply", rid, text="private-reply")
        self.assertEqual(self.hub("take", rid, root=other, invite=second_invite, room="other")["text"],
                         "other-data")
        self.assertNotIn("owner_approval", self.hub("ack", rid, root=other, invite=second_invite, room="other"))
        with self.assertRaises(Hold):
            manual.exchange(other, second, "take", rid)
        recipient = session_setup.partner(self.root, "sample")
        self.assertEqual(manual.exchange(self.root, recipient, "take", rid)["text"], "private-reply")
        manual.exchange(self.root, recipient, "ack", rid)
        self.step("status", "reuse_connection")
        self.assertEqual(session_setup.manage(other, "status")["reason"], "reconcile_first")

    def test_stopped_work_is_not_evidence_of_collection(self):
        child = self.paired()
        tp = session_setup.partner(self.root, "sample")
        manual.exchange(self.root, tp, "request", "stop-me", text="work")
        manual.exchange(self.root, tp, "stop", "stop-me")
        self.hub("take", "stop-me")
        self.hub("ack-stop", "stop-me")
        child.terminate()
        child.wait(timeout=5)
        self.step("reconnect", "reconcile_first")

    def test_expired_unopened_invitation_and_failed_replacement(self):
        self.prepare()
        before = self.registry.read_bytes()
        with patch.object(connect.time, "time", return_value=time.time() + 90000):
            self.step(reason="reconnect_required")
            with patch.object(connect, "_save", side_effect=OSError()):
                self.assertEqual(self.step("reconnect")["decision"], "hold")
            self.assertEqual(self.registry.read_bytes(), before)
            self.step("reconnect", "replace_expired")
            self.step("prepare", "reuse_invitation")

    def test_no_adoption_of_other_connect_registration(self):
        req = dict(project_id="sample", role="thinking_partner", key="f" * 64,
                   session_id="synthetic-tp", expires_at=int(time.time()) + 90)
        approval = connect.execute(self.root, "plan", req)["approval"]
        connect.execute(self.root, "register", dict(req, approval=approval))
        before = self.registry.read_bytes()
        self.step("prepare", "existing_registration")
        self.step("reconnect", "existing_registration")
        self.assertEqual(self.registry.read_bytes(), before)

    def test_inherited_workspace_and_added_files_are_not_trusted(self):
        (self.home / "CLAUDE.md").write_text("unrelated")
        self.step(reason="inherited_workspace")
        self.assertFalse(self.registry.exists())
        (self.home / "CLAUDE.md").rename(self.home / "unrelated")
        self.prepare()
        (self.folder / ".mcp.json").write_text("{}")
        self.step("prepare", "workspace_changed")

    def test_duplicate_arguments_and_language_selection(self):
        from thinkrelay.cli import _arguments
        with self.assertRaisesRegex(Hold, "duplicate_argument"):
            _arguments(["session", "prepare", "--tp-approval", "--tp-approval"])
        _, opts = _arguments(["session", "prepare", "--lang", "en", "--conversation-lang", "ja"])
        result = session_setup.manage(self.root, **opts)
        self.assertEqual(result["hub_prompt"]["text"], "Start listening as the Hub.")

    def test_generated_relay_waits_receives_and_returns_to_idle(self):
        # A disposable local Python process supplies the process anchor. It launches
        # only the generated relay. No Claude installation or credentials needed.
        self.prepare(tp_approval=True)
        binary = self.root.parent / "claude"
        binary.symlink_to("/usr/bin/python3")
        code = """
import subprocess, sys
def call(*args):
    print(subprocess.check_output(['./relay', *args], timeout=8).decode().strip(), flush=True)
call("start", "--tp-approval")
call("wait")
call("take", "demo")
call("ack", "demo")
sys.stdin.readline()
"""
        env = dict(CLAUDE_CODE_SESSION_ID="fixture-room", PATH="/usr/bin:/bin")
        with subprocess.Popen([binary, "-IBS", "-c", code], env=env, cwd=self.folder,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as child:
            def result():
                import select
                self.assertTrue(select.select([child.stdout], [], [], 10)[0])
                return json.loads(child.stdout.readline())

            try:
                self.assertEqual(result()["status"], "hub_ready")
                self.step("accept", "reuse_connection")
                for _ in range(40):
                    if self.step("status")["listener"] == "waiting":
                        break
                    time.sleep(0.05)
                self.assertEqual(check_session(self.root, "sample")["reason"], "ready_for_approval")
                tp = session_setup.partner(self.root, "sample")
                manual.exchange(self.root, tp, "request", "demo", text="fixture")
                self.assertEqual(result()["pending"], ["demo"])
                self.assertEqual(result()["text"], "fixture")
                self.assertEqual(result()["status"], "received")
                self.assertEqual(self.step("status", "reconcile_first")["listener"], "idle")
            finally:
                child.stdin.close()
                child.wait(timeout=12)
            self.assertEqual(child.returncode, 0, child.stderr.read())
        self.step("reconnect", "reconcile_first")
