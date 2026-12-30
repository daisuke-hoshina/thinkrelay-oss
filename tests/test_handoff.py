"""One durable publication even if the sender loses its acknowledgement."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from thinkrelay.handoff import deliver_once
from thinkrelay.validation import Hold


class HandoffTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.visible = self.folder / "candidate.json"
        self.intent = self.folder / "candidate.intent"

    def send(self, payload=b'{"run":"one","target":"abc"}'):
        return deliver_once(self.folder, "candidate", payload)

    def test_lost_ack_and_conflicting_retry(self):
        self.assertTrue(self.send())
        before = self.visible.stat()
        self.assertFalse(self.send())
        with self.assertRaises(Hold):
            self.send(b'{"run":"two","target":"abc"}')
        self.assertTrue(self.intent.samefile(self.visible))
        after = self.visible.stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))

    def test_failure_before_publication_is_not_retried(self):
        with patch("thinkrelay.handoff.os.link", side_effect=OSError):
            with self.assertRaises(Hold):
                self.send()
        self.assertTrue(self.intent.is_file())
        with self.assertRaises(Hold):
            self.send()
        self.assertFalse(self.visible.exists())

    def test_removed_or_replaced_destination_is_not_recreated(self):
        self.send()
        self.visible.unlink()
        with self.assertRaises(Hold):
            self.send()
        self.assertFalse(self.visible.exists())
        self.visible.write_bytes(self.intent.read_bytes())
        with self.assertRaises(Hold):
            self.send()

    def test_existing_destination_is_never_overwritten(self):
        self.visible.write_bytes(b"earlier target")
        with self.assertRaises(Hold):
            self.send()
        self.assertEqual(self.visible.read_bytes(), b"earlier target")
        with self.assertRaises(Hold):
            self.send()

    def test_untrusted_paths_and_invalid_payloads(self):
        for stage, body in [("../other", b"payload"), ("a/b", b"x"), ("a", ""), ("a", b"")]:
            with self.assertRaises(Hold):
                deliver_once(self.folder, stage, body)
        self.folder.chmod(0o755)
        with self.assertRaises(Hold):
            self.send()
        self.folder.chmod(0o700)
        self.assertEqual(list(self.folder.iterdir()), [])
        other = self.folder / "existing"
        other.write_bytes(b"preserved")
        self.intent.symlink_to(other)
        with self.assertRaises(Hold):
            self.send()
        self.assertEqual(other.read_bytes(), b"preserved")
        self.assertFalse(self.visible.exists())

    def test_concurrent_senders(self):
        def send(_):
            try:
                return self.send()
            except Hold:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(send, range(10))).count(True), 1)
        self.assertFalse(self.send())
        self.assertEqual(os.stat(self.visible).st_nlink, 2)
