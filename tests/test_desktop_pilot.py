"""One local desktop handoff. All clients and session identifiers are synthetic."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import time

import test_adapter
from thinkrelay import connect, mailbox
from thinkrelay.validation import Hold


BASE = Path(__file__).resolve().parents[1] / "examples" / "desktop"
spec = importlib.util.spec_from_file_location("desktop_demo", BASE / "pilot.py")
pilot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pilot)


class DesktopPilot(test_adapter.Prepared):
    def setUp(self):
        super().setUp()
        self.folder = self.root.parent / "screen"
        self.folder.mkdir(mode=0o700)
        shutil.copyfile(BASE / "relay", self.folder / "relay")
        (self.folder / "relay").chmod(0o700)
        self.tp = self.register("thinking_partner", "mock-tp")
        self.assertEqual(mailbox.execute(self.root, "init", self.tp)["entries"], 0)

    def register(self, role, session):
        actor = dict(project_id="sample", role=role, session_id=session, key=secrets.token_hex(32))
        plan = dict(actor, expires_at=int(time.time()) + 300)
        approval = connect.execute(self.root, "plan", plan)["approval"]
        result = connect.execute(self.root, "register", dict(plan, approval=approval))
        return dict(actor, registration_id=result["registration_id"])

    def prepare(self, sender):
        self.hub = self.register("hub", sender)
        for party in self.tp, self.hub:
            party["pair_id"] = mailbox.execute(self.root, "plan", party)["pair_id"]
            mailbox.execute(self.root, "join", party)
        return self.root, self.tp, self.hub

    def call(self, *args, session="fake-room", failure=False):
        result = subprocess.run(["./relay", *args], cwd=self.folder,
                                env=dict(CLAUDE_CODE_SESSION_ID=session), timeout=12,
                                stdin=subprocess.DEVNULL, text=True, capture_output=True)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.returncode, 2 if failure else 0)
        if failure:
            self.assertEqual(result.stdout, "HOLD\n")
        return result.stdout.strip()

    def start(self, checks=2, *, recheck=None):
        # Some CI environments prohibit bind even for a private local path.
        # Distinguish that restriction from a permission failure in the pilot.
        probe = self.root.parent / "probe.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as trial:
            try:
                trial.bind(str(probe))
            except PermissionError:
                self.skipTest("sandbox disallows Unix socket bind")
            probe.unlink()
        server = self.enterContext(pilot.endpoint(self.folder))
        pool = self.enterContext(ThreadPoolExecutor(1))
        return pool.submit(pilot.serve, server, self.prepare, "demo", [29, 47], checks, 5,
                           recheck=recheck)

    def state(self):
        return mailbox.execute(self.root, "status", self.tp)["requests"]["demo"]["state"]

    def test_two_answers_collected_without_proving_two_agents(self):
        done = self.start()
        self.assertEqual(self.call("listen"), "SUM 29 47 CHECKS 2")
        self.assertEqual(self.call("reply", "76", "76"), "COLLECTED")
        self.assertEqual(done.result(), dict(state="collected", correct=True, checks=2,
                                             external_identity_verified=False, subagents_verified=False))
        self.assertEqual(self.state(), "collected")

    def test_wrong_answer_is_not_a_pass(self):
        done = self.start(1)
        self.assertEqual(self.call("listen"), "SUM 29 47 CHECKS 1")
        self.assertEqual(self.call("reply", "99"), "COLLECTED")
        self.assertFalse(done.result()["correct"])

    def test_session_switch_fails_before_reply(self):
        done = self.start()
        self.call("listen")
        self.call("reply", "76", "76", session="another-room", failure=True)
        with self.assertRaises(ValueError):
            done.result()
        self.assertEqual(self.state(), "received")

    def test_lost_read_is_not_reissued(self):
        done = self.start()
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
            client.settimeout(5)
            client.connect(str(self.folder / ".relay.sock"))
            client.sendall(b"a" * 64 + b" listen")
            self.assertIn(b"SUM", client.recv(64))
        with self.assertRaises(ValueError):
            done.result()
        self.assertEqual(self.state(), "taking_request")
        with self.assertRaises(Hold):
            mailbox.execute(self.root, "take", dict(self.hub, request_id="demo"))

    def test_duplicate_start_is_not_a_second_request(self):
        done = self.start()
        self.call("listen")
        self.call("listen", failure=True)
        with self.assertRaises(ValueError):
            done.result()
        self.assertEqual(self.state(), "received")

    def test_stop_disallows_reply(self):
        done = self.start()
        self.call("listen")
        mailbox.execute(self.root, "stop", dict(self.tp, request_id="demo"))
        self.call("reply", "76", "76", failure=True)
        with self.assertRaises(Hold):
            done.result()
        self.assertEqual(self.state(), "stop_requested")

    def test_revocation_between_listen_and_reply(self):
        enabled = True

        def authorize():
            if not enabled:
                raise RuntimeError("revoked")

        done = self.start(recheck=authorize)
        self.call("listen")
        enabled = False
        self.call("reply", "76", "76", failure=True)
        with self.assertRaisesRegex(RuntimeError, "revoked"):
            done.result()
        self.assertEqual(self.state(), "received")

    def test_reject_malformed_commands_and_empty_identity(self):
        self.call("listen", session="", failure=True)
        self.call("reply", "76\n", failure=True)
        self.call("reply", "76", "cmd", failure=True)
        self.call("other", failure=True)
        self.assertEqual(mailbox.execute(self.root, "init", self.tp)["entries"], 0)

    def test_do_not_share_an_existing_folder(self):
        (self.folder / "unrelated").touch()
        with self.assertRaises(ValueError), pilot.endpoint(self.folder):
            self.fail()
