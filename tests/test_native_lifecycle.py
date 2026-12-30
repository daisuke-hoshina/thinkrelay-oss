"""Cooperative login changes, without any provider interface or login data."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, ExitStack
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

import test_adapter
from thinkrelay import connect, native_lifecycle, native_owner_probe as probe
from thinkrelay.native_lifecycle import Intake, manage
from thinkrelay.validation import Hold


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.reader = Intake(self.folder)

    def closed(self):
        with self.assertRaisesRegex(Hold, "native_owner_unavailable"):
            self.reader.generation()

    def test_closed_until_checked_and_each_restart_is_fresh(self):
        seen = set()
        for _ in range(3):
            self.closed()
            with manage(self.folder) as refresh:
                self.closed()
                for _ in range(2):
                    refresh(lambda: True)
                    current = self.reader.generation()
                    self.assertEqual(current, Intake(self.folder).generation())
                    self.assertNotIn(current, seen)
                    seen.add(current)
                    self.assertTrue(all(item.stat().st_size == 0 for item in self.folder.iterdir()))
            self.closed()
            with self.assertRaises(Hold):
                refresh(lambda: True)

    def test_failed_or_missing_confirmation_never_restores_the_previous_generation(self):
        with manage(self.folder) as refresh:
            for incomplete in (False, None, 1, "ok"):
                refresh(lambda: True)
                with self.assertRaisesRegex(Hold, "native_update_unverified"):
                    refresh(lambda: incomplete)
                self.closed()
            refresh(lambda: True)
            with self.assertRaisesRegex(Hold, "native_update_unverified"):
                refresh(Mock(side_effect=TimeoutError))
            self.closed()
        with manage(self.folder) as restart:
            self.closed()
            restart(lambda: True)

    def test_single_owner_and_no_recursive_refresh(self):
        with manage(self.folder) as refresh:
            refresh(lambda: True)
            old = self.reader.generation()
            with self.assertRaises(Hold), manage(self.folder):
                self.fail("simultaneous owners")
            self.assertEqual(self.reader.generation(), old)
            with self.assertRaises(Hold):
                refresh(lambda: refresh(lambda: True))
            self.closed()

    def test_update_cannot_overlap_a_receipt_and_refuses_new_arrivals_before_drain(self):
        check = Mock(return_value=True)
        with manage(self.folder) as refresh:
            refresh(lambda: True)
            with self.reader.lease() as old, self.reader.lease():
                with self.assertRaisesRegex(Hold, "native_receipts_inflight"):
                    refresh(check)
                check.assert_not_called()
                self.closed()
            self.closed()
            refresh(check)
            check.assert_called_once_with()
            self.assertNotEqual(old, self.reader.generation())

    def test_restart_cannot_skip_drain(self):
        with ExitStack() as inflight:
            with manage(self.folder) as refresh:
                refresh(lambda: True)
                inflight.enter_context(self.reader.lease())
            self.closed()
            with manage(self.folder) as restart:
                with self.assertRaisesRegex(Hold, "native_receipts_inflight"):
                    restart(lambda: True)
                self.closed()

    def test_during_change_and_duplicate_updaters(self):
        entered, release = Event(), Event()

        def check():
            entered.set()
            return release.wait(5)

        with manage(self.folder) as refresh, ThreadPoolExecutor(1) as worker:
            refresh(lambda: True)
            old = self.reader.generation()
            updating = worker.submit(refresh, check)
            try:
                self.assertTrue(entered.wait(5))
                self.closed()
                with self.assertRaises(Hold):
                    refresh(lambda: True)
            finally:
                release.set()
            updating.result(timeout=5)
            self.assertNotEqual(old, self.reader.generation())

    def test_process_exit_during_active_use_and_during_update(self):
        # os._exit deliberately bypasses all Python cleanup in this test child.
        code = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from thinkrelay.native_lifecycle import manage
def leave():
    os._exit(17)
with manage(Path(sys.argv[2])) as refresh:
    refresh(lambda: True)
    os.write(1, b'1')
    if os.read(0, 1) == b'U':
        refresh(leave)
    leave()
"""
        library = Path(native_lifecycle.__file__).resolve().parents[1]
        for exit_mode in (b"A", b"U"):
            with subprocess.Popen([sys.executable, "-IBS", "-c", code, library, self.folder],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={}) as child:
                try:
                    self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                    self.assertEqual(child.stdout.read(1), b"1")
                    old = self.reader.generation()
                    child.communicate(exit_mode, timeout=5)
                    self.assertEqual(child.returncode, 17)
                finally:
                    if child.poll() is None:
                        child.kill()
            self.closed()
            with manage(self.folder) as restart:
                self.closed()
                restart(lambda: True)
                self.assertNotEqual(old, self.reader.generation())

    def test_unknown_contents_and_symlinks_are_never_followed(self):
        bogus = self.folder / "other"
        bogus.touch()
        with self.assertRaises(Hold), manage(self.folder):
            self.fail("foreign directory")
        self.assertEqual(list(self.folder.iterdir()), [bogus])
        bogus.unlink()
        (self.folder / "manager").symlink_to(bogus)
        with self.assertRaises(Hold), manage(self.folder):
            self.fail("symlink")
        self.assertFalse(bogus.exists())

    def test_unsafe_or_changed_marker_blocks_until_reconciled(self):
        with manage(self.folder) as refresh:
            refresh(lambda: True)
            marker = next(self.folder.glob("live-*"))
            self.folder.chmod(0o750)
            self.closed()
            self.folder.chmod(0o700)
            marker.chmod(0o620)
            self.closed()
            marker.chmod(0o600)
            marker.write_bytes(b"x")
            self.closed()
            with self.assertRaises(Hold):
                refresh(lambda: True)
            self.assertEqual(marker.read_bytes(), b"x")

    def test_file_replacement_cannot_republish_a_live_marker(self):
        with manage(self.folder) as refresh:
            refresh(lambda: True)
            marker = next(self.folder.glob("live-*"))
            replacement = self.folder / "replacement"
            replacement.touch(mode=0o600)
            replacement.replace(marker)
            self.closed()


class Receipts(test_adapter.Prepared):
    def setUp(self):
        super().setUp()
        self.enterContext(chdir(self.root))
        self.folder = self.root.parent / "owner"
        self.folder.mkdir()
        self.refresh = self.enterContext(manage(self.folder))
        self.refresh(lambda: True)
        self.owner = probe._register(self.root, "sample", "codex", "session",
                                     lambda: "session", Intake(self.folder))
        self.notice, self.accept = probe._reserve(self.owner, "waiting")
        self.run = self.owner.gate.status("waiting")["runs"][0]["run_id"]

    def test_no_new_scope_no_rebinding_and_no_consumption_while_stopped(self):
        def check():
            with self.assertRaises(Hold):
                self.owner.scope("another", self.notice)
            with self.assertRaises(Hold):
                self.accept(self.notice)
            return True

        self.refresh(check)
        with self.assertRaisesRegex(Hold, "login_changed"):
            self.accept(self.notice)
        with self.assertRaisesRegex(Hold, "native_reservation_unverified"):
            self.owner.bind("waiting", self.run)
        fresh, accept = probe._reserve(self.owner, "fresh")
        self.assertFalse(accept(fresh)["launch_authorized"])
        self.assertEqual(self.owner.gate.status("waiting")["used"], 0)
        status = connect.execute(self.root, "status", dict(project_id="sample", role="implementation"))
        self.assertEqual((status["pending"], status["acknowledged"]), (1, 1))

    def test_lost_publication_after_claim_holds_unknown_even_after_recovery(self):
        original = connect.owner_ack
        check = Mock(return_value=True)
        reasons = []

        def race(*args):
            try:
                self.refresh(check)
            except Hold as exc:
                reasons.append(exc.args[0])
            return original(*args)

        with patch.object(connect, "owner_ack", race), self.assertRaisesRegex(Hold, "native_receipt_unknown"):
            self.accept(self.notice)
        self.assertEqual(reasons, ["native_receipts_inflight"])
        check.assert_not_called()
        self.refresh(check)
        with self.assertRaises(Hold):
            self.accept(self.notice)
        self.assertEqual(self.owner.gate.status("waiting")["hold_reason"], "execution_unknown")

    def test_missed_change_notifications_do_not_allow_rebinding_on_a_new_connection(self):
        from dataclasses import replace
        from thinkrelay.governance import Governance
        from thinkrelay.ledger import Ledger

        self.refresh(lambda: True)
        self.refresh(lambda: True)
        ledger = self.owner.gate.ledger
        reopened = replace(self.owner, intake=Intake(self.folder),
                           gate=Governance(Ledger(ledger.registry, ledger.hub)))
        with self.assertRaisesRegex(Hold, "native_reservation_unverified"):
            reopened.bind("waiting", self.run)
        self.assertEqual(reopened.gate.status("waiting")["used"], 0)

    def test_no_change_during_final_ledger_write(self):
        gate = self.owner.gate
        save = gate._accept
        check = Mock(return_value=True)

        def saving(*args, **kwargs):
            with self.assertRaisesRegex(Hold, "native_receipts_inflight"):
                self.refresh(check)
            return save(*args, **kwargs)

        with patch.object(gate, "_accept", side_effect=saving) as write:
            self.assertFalse(self.accept(self.notice)["launch_authorized"])
        write.assert_called_once()
        check.assert_not_called()
        self.refresh(check)
        self.assertEqual(gate.status("waiting")["runs"][0]["state"], "verified")
