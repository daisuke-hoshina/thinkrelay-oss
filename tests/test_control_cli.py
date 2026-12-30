"""The owner can stop new starts without a live Hub or a writable SQLite connection."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import thinkrelay
from thinkrelay.validation import Refusal


class OwnerCommands(unittest.TestCase):
    def setUp(self):
        self.area = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.base = self.area / "demo"
        self.store = self.base / "A" / "store"
        script = Path(__file__).resolve().parents[1] / "examples" / "prepare_demo.py"
        subprocess.run([sys.executable, "-IB", str(script), str(self.base)], check=True)
        self.hub = ["--registry", self.base / "registry.json", "--source", self.base / "hub.json"]
        self.cli("init", *self.hub)

    def cli(self, verb, *args, expected=0, cwd=None):
        package = str(Path(thinkrelay.__file__).resolve().parents[1])
        reply = subprocess.run(
            [sys.executable, "-BPS", "-m", "thinkrelay", verb, *map(str, args)],
            cwd=cwd or self.base / "A", env=dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", PYTHONPATH=package),
            text=True, capture_output=True, timeout=25,
        )
        self.assertEqual(reply.returncode, expected, (reply.stdout, reply.stderr))
        self.assertFalse(reply.stderr)
        return json.loads(reply.stdout)

    def stop(self, *extra, store=None, project="A", expected=0):
        return self.cli("emergency-stop", "--project-id", project, "--store", store or self.store,
                        *extra, expected=expected, cwd=self.area)

    def test_owner_stop_during_write_transaction_and_repeat(self):
        path = self.store / "thinkrelay.sqlite3"
        original = path.read_bytes()
        with closing(sqlite3.connect(path)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE authority SET owner='uncommitted'")
            self.assertEqual(self.stop(), dict(project_id="A", stop_requested=True, duplicate=False))
            self.assertTrue(self.stop()["duplicate"])
        self.assertEqual(path.read_bytes(), original)
        self.assertTrue((self.store / "STOP").is_dir())
        self.assertEqual(list((self.base / "B/store").iterdir()), [])

    def test_stop_rejects_a_linked_database_side_file(self):
        outside = self.base / "B/store/unrelated"
        outside.write_bytes(b"unchanged")
        (self.store / "thinkrelay.sqlite3-journal").symlink_to(outside)
        self.stop(expected=2)
        self.assertFalse((self.store / "STOP").exists())
        self.assertEqual(outside.read_bytes(), b"unchanged")

    def test_stop_cannot_switch_projects_or_write_into_an_empty_location(self):
        self.stop(project="B", expected=2)
        self.stop("--project-id", "B", expected=2)
        self.stop(store=self.base / "B/store", expected=2)
        self.stop(store=Path("demo/A/store"), expected=2)
        alias = self.area / "alias"
        alias.symlink_to(self.store)
        self.stop(store=alias, expected=2)
        clone = self.base / "B/store/thinkrelay.sqlite3"
        clone.write_bytes((self.store / "thinkrelay.sqlite3").read_bytes())
        clone.chmod(0o600)
        self.stop(store=clone.parent, expected=2)
        for folder in (self.store, clone.parent):
            self.assertFalse((folder / "STOP").exists())

    def test_existing_stop_link_never_writes_to_target(self):
        other = self.base / "B/store"
        (self.store / "STOP").symlink_to(other)
        self.stop(expected=2)
        self.assertEqual(list(other.iterdir()), [])

    def test_older_ledger_is_left_intact(self):
        path = self.store / "thinkrelay.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA user_version=5")
        before = path.read_bytes()
        self.stop(expected=2)
        self.cli("pending", *self.hub, expected=2)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.store / "STOP").exists())

    def test_stop_and_query_use_separate_processes(self):
        from thinkrelay.control_demo import _example, _source
        now = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=10)
        case = self.enterContext(_example(self.area / "owner", now))
        key = case.reserve()
        for name, data in [("registration", case.registry), ("sender", _source("h"))]:
            (case.root / name).write_text(json.dumps(data))
        result = self.cli("governance-status", "--decision-id", "D1", "--registry", "registration",
                          "--source", "sender", cwd=case.root)
        self.assertEqual((result["reserved"], result["used"]), (1, 0))
        self.stop(store=case.root / "store", project="demo")
        with self.assertRaises(Refusal):
            case.gate.execute(key, case.launch)
        self.assertEqual(case.receipts, [])

    def test_packaged_demo(self):
        summary = self.cli("governance-demo", cwd=self.area)
        self.assertEqual(summary["race"], dict(launches=1, outcomes=["blocked", "verified"],
                                              used=1, remaining=0, spent=10, resume_reason="run_updated"))
        lost = summary["lost_reply"]
        self.assertEqual((lost["launches"], lost["before"], lost["after"]), (1, "unknown", "verified"))
        self.assertEqual(summary["disputed_cost"]["launches"], 1)
        self.assertTrue(summary["disputed_cost"]["hold_reason"])
        self.assertEqual(summary["blocked"], dict(revoked="revoked", expired="expired",
                                                  emergency_stop="emergency_stop",
                                                  wrong_target="outside_decision", budget="budget_exceeded"))
        self.assertEqual(summary["unexpected_launches"], 0)
        self.cli("governance-demo", "--execute", expected=2)
