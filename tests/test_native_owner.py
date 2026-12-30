"""Owner-side receipt with a real local ledger and Connect, no CLI or login data."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import io
from pathlib import Path
from threading import Barrier
import time
from unittest.mock import Mock, patch

import test_adapter
from thinkrelay import cli, connect, control_demo, native_owner_probe as probe, native_runtime
from thinkrelay.governance import Governance
from thinkrelay.ledger import Ledger
from thinkrelay.validation import Hold, Refusal


class Owner(test_adapter.Prepared):
    def setUp(self):
        super().setUp()
        self.enterContext(chdir(self.root))
        self.generation = "a" * 64
        self.peer = "fixture-session"
        intake = Mock()
        intake.generation.side_effect = lambda: self.generation
        intake.lease.side_effect = nullcontext
        self.owner = probe._register(self.root, "sample", "codex",
                                     self.peer, lambda: self.peer, intake)
        self.gate = self.owner.gate
        self.partner = control_demo._source("p", "sample")
        self.notice, self.accept = probe._reserve(self.owner, "one")
        self.run = self.gate.status("one")["runs"][0]["run_id"]

    def counts(self, used, pending, acknowledged):
        state = self.gate.status("one")
        self.assertEqual((state["used"], state["spent"]), (used, 0))
        linked = connect.execute(self.root, "status", dict(project_id="sample", role="implementation"))
        self.assertEqual((linked["pending"], linked["acknowledged"]), (pending, acknowledged))

    def test_only_bound_opaque_id_is_accepted(self):
        for bad in ("x", self.notice + "\n", "\u3000"*64, {"notice_id": self.notice}, None,
                    self.notice.encode(), self.notice.upper(), "b"*64):
            with self.subTest(kind=type(bad)), self.assertRaisesRegex(Hold, "native_wrong_notice"):
                self.accept(bad)
        for value in (self.peer, self.owner.key, self.owner.registration_id):
            self.assertNotIn(value, repr(self.owner))
        self.counts(0, 1, 0)
        self.assertEqual(self.accept(self.notice), dict(status="acknowledged", launch_authorized=False))
        self.counts(1, 0, 1)

    def test_other_pending_notice_in_same_registration(self):
        other, deliver = probe._reserve(self.owner, "two")
        with self.assertRaisesRegex(Hold, "native_wrong_notice"):
            self.accept(other)
        self.counts(0, 2, 0)
        self.accept(self.notice)
        self.counts(1, 1, 1)
        deliver(other)
        self.counts(1, 0, 2)

    def test_lost_or_changed_session_blocks_before_claim(self):
        self.peer = "different"
        with self.assertRaisesRegex(Hold, "native_unverified_peer"):
            self.accept(self.notice)
        self.counts(0, 1, 0)

    def test_changed_login_cannot_rebind_previous_decision(self):
        for value in ("b"*64, "", None, 0):
            self.generation = value
            with self.assertRaises(Hold):
                self.accept(self.notice)
            with self.assertRaises(Hold):
                self.owner.bind("one", self.run)
        self.counts(0, 1, 0)

    def test_new_decision_after_rotation_does_not_release_stale_notice(self):
        self.generation = "c"*64
        newer, accept = probe._reserve(self.owner, "fresh")
        with self.assertRaisesRegex(Hold, "login_changed"):
            self.accept(self.notice)
        self.assertFalse(accept(newer)["launch_authorized"])
        self.counts(0, 1, 1)
        with self.assertRaises(Hold):
            accept(self.notice)

    def test_rebinding_other_recipient_role_session_or_run(self):
        for kw in (dict(role="hub"), dict(adapter="claude-code"), dict(session_id="another"),
                   dict(registration_id="another")):
            with self.assertRaises(Hold):
                replace(self.owner, **kw).bind("one", self.run)
        with self.assertRaises(Hold):
            self.owner.bind("one", "other")
        with self.assertRaisesRegex(Hold, "receiver_mismatch"):
            replace(self.owner, key="b"*64).bind("one", self.run)(self.notice)
        self.counts(0, 1, 0)

    def test_decision_revoke(self):
        self.gate.revoke(self.partner, "one", "cancel")
        with self.assertRaises(Hold):
            self.accept(self.notice)
        self.counts(0, 1, 0)

    def test_expired_decision(self):
        self.gate.ledger.clock = lambda: datetime.now(UTC) + timedelta(minutes=5)
        with self.assertRaises(Hold):
            self.accept(self.notice)
        self.assertEqual(self.gate.status("one")["hold_reason"], "expired")
        self.counts(0, 1, 0)

    def test_stops_at_either_project_or_ledger(self):
        (self.root / ".thinkrelay/state/STOP").touch()
        with self.assertRaises(Hold):
            self.accept(self.notice)
        self.counts(0, 1, 0)
        (self.root / "store/STOP").touch()
        self.assertEqual(self.gate.status("one")["hold_reason"], "emergency_stop")
        with self.assertRaisesRegex(Hold, "native_reservation_unverified"):
            self.accept(self.notice)
        self.counts(0, 1, 0)

    def test_changes_to_project_policy(self):
        self.config.write_text(self.config.read_text().replace("medium", "high"))
        with self.assertRaises(Hold):
            self.accept(self.notice)
        self.counts(0, 1, 0)

    def test_registration_revoke(self):
        connect.execute(self.root, "revoke", self.owner.address)
        with self.assertRaises(Hold):
            self.accept(self.notice)
        self.assertEqual(self.gate.status("one")["used"], 0)

    def test_previously_acknowledged_notice_is_not_a_receipt(self):
        connect.execute(self.root, "ack", dict(self.owner.address, session_id=self.peer,
                                               key=self.owner.key, notice_id=self.notice))
        with self.assertRaisesRegex(Hold, "native_missing_notice"):
            self.accept(self.notice)
        self.counts(0, 0, 1)

    def test_simultaneous_claims_on_separate_connections(self):
        barrier = Barrier(2, timeout=10)

        def take(_):
            ledger = self.gate.ledger
            gate = Governance(Ledger(ledger.registry, ledger.hub))
            accept = replace(self.owner, gate=gate).bind("one", self.run)
            barrier.wait()
            try:
                return accept(self.notice)["status"]
            except Refusal:
                return "held"

        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertCountEqual(workers.map(take, range(2)), ["acknowledged", "held"])
        self.counts(1, 0, 1)
        with self.assertRaises(Hold):
            self.owner.bind("one", self.run)

    def after_claim(self, change, *, after_save=False):
        original = connect.owner_ack

        def delayed(root, request, recheck):
            if after_save:
                original(root, request, recheck)
                raise TimeoutError("lost local reply")
            change()
            return original(root, request, recheck)

        with patch.object(connect, "owner_ack", delayed), self.assertRaisesRegex(Hold, "native_receipt_unknown"):
            self.accept(self.notice)
        self.assertEqual(self.gate.status("one")["runs"][0]["state"], "unknown")
        self.counts(1, int(not after_save), int(after_save))
        with self.assertRaises(Hold):
            self.accept(self.notice)
        with self.assertRaises(Hold):
            self.owner.bind("one", self.run)

    def test_rotation_after_claim(self):
        self.after_claim(lambda: setattr(self, "generation", "e"*64))

    def test_revoke_after_claim(self):
        self.after_claim(lambda: self.gate.revoke(self.partner, "one", "revoke-in-flight"))

    def test_lost_reply_cannot_repeat_ack(self):
        self.after_claim(None, after_save=True)

    def test_generation_changes_while_saving_receipt(self):
        original = connect._save

        def rotate(directory, data):
            original(directory, data)
            self.generation = "f"*64

        with patch.object(connect, "_save", rotate), self.assertRaisesRegex(Hold, "native_receipt_unknown"):
            self.accept(self.notice)
        self.assertEqual(self.gate.status("one")["hold_reason"], "execution_unknown")
        self.counts(1, 0, 1)
        with self.assertRaises(Hold):
            self.owner.bind("one", self.run)

    def test_mode_and_mounts_are_bounded(self):
        args = ["native", "probe", "--adapter", "codex", "--check-owner"]
        self.assertEqual(cli._arguments(args)[1]["mode"], "owner")
        for extra in ("--check-owner", "--check-separation", "--check-rotation", "--login"):
            with self.assertRaises(Hold):
                cli._arguments(args + [extra])
        with self.assertRaises(Hold):
            cli._arguments(["connect", *args[1:]])
        with self.assertRaises(Hold):
            native_runtime._command("codex", 99, mode="owner")
        command = native_runtime._command("codex", 99, mode="owner", fixture_fd=98)
        i = command.index("/run/owner")
        self.assertEqual(command[i-2:i], ["--ro-bind", "/proc/self/fd/98"])
        self.assertNotIn("--share-net", command)
        self.assertIn("--unshare-all", command)
        for name in (str(Path.home()), str(self.root), "auth.json", ".credentials.json"):
            self.assertNotIn(name, " ".join(command))

    def test_protocol_rejects_malformed_or_incomplete_ids_and_timeouts(self):
        with patch.object(probe.select, "select", return_value=([1], [], [])):
            for data in (b"", b"0"*63, b"z"*64, b" "*64, b"\n"*64):
                with self.assertRaises(Hold):
                    probe._read_id(Mock(stdout=io.BytesIO(data)), time.monotonic()+1)
            with self.assertRaises(Hold):
                probe._read_id(Mock(), time.monotonic()-1)
