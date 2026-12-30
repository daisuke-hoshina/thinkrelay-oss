"""Use the public commands in independent processes against a synthetic project."""

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import thinkrelay


class LedgerCommands(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "example"
        prepare = Path(__file__).resolve().parents[1] / "examples" / "prepare_demo.py"
        subprocess.run([sys.executable, "-IB", str(prepare), str(self.root)], check=True)

    def command(self, verb, *args, expected=0, source="hub", registry="registry"):
        package = Path(thinkrelay.__file__).resolve().parents[1]
        proc = subprocess.run(
            [sys.executable, "-BPS", "-m", "thinkrelay", verb,
             "--registry", str(self.root / f"{registry}.json"),
             "--source", str(self.root / f"{source}.json"), *map(str, args)],
            env=dict(os.environ, PYTHONPATH=str(package)), cwd=self.root / "A",
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, expected, proc.stderr or proc.stdout)
        self.assertEqual(proc.stderr, "")
        result = json.loads(proc.stdout)
        if expected:
            self.assertEqual(result["decision"], {1: "deny", 2: "hold"}[expected])
            self.assertTrue(result["reason"])
        return result

    def receive(self, sender, message, expected=0):
        return self.command("receive", "--sender", self.root / f"{sender}.json",
                            "--message", self.root / f"{message}.json", expected=expected)

    def test_receive_replay_and_resume(self):
        report = self.command("init", "--lang", "ja")
        self.assertTrue(report["initialized"])
        self.assertEqual(report["hub_prompt"]["language"], "ja")
        self.assertFalse(self.receive("partner", "request")["duplicate"])
        self.assertTrue(self.receive("partner", "request")["duplicate"])
        self.assertFalse(self.receive("hub", "dispatch")["duplicate"])
        self.assertTrue(self.receive("hub", "dispatch")["duplicate"])
        self.assertEqual(self.command("recover"), {"unknown": []})
        self.command("init", expected=2)
        tasks = self.command("status", "--request-id", "demo-1")["tasks"]
        pending = self.command("pending")["requests"]
        self.assertEqual([r["request_id"] for r in pending], ["demo-1"])
        self.assertEqual([t["state"] for t in tasks], ["assigned"])
        self.assertTrue(self.command("outbox")["messages"])
        self.assertEqual(list((self.root / "B/store").iterdir()), [])

    def test_missing_database_and_untrusted_inputs(self):
        self.command("outbox", expected=2)
        self.command("init", registry="shared-hook", expected=2)
        self.command("init", source="spoke", expected=1)
        self.command("init", "--source", self.root / "spoke.json", expected=2)
        self.assertEqual(list((self.root / "A/store").iterdir()), [])
        self.command("init")
        self.receive("spoke", "request", expected=1)
        (self.root / "bad.json").write_bytes(b'{"id":"private-value","id":1}')
        result = self.receive("partner", "bad", expected=2)
        self.assertNotIn("private-value", str(result))
        self.assertEqual(self.command("outbox"), {"messages": []})

    def test_reply_failure_does_not_partially_accept_request(self):
        self.command("init")
        path = self.root / "A/store/thinkrelay.sqlite3"
        # Simulate a failure exactly at the transaction's outgoing message write.
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TRIGGER stop_reply BEFORE INSERT ON outbox
                          BEGIN SELECT RAISE(ABORT, 'synthetic'); END""")
            self.receive("partner", "request", expected=2)
            for table in ("requests", "tasks", "messages", "outbox"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,))
            db.execute("DROP TRIGGER stop_reply")
        self.assertFalse(self.receive("partner", "request")["duplicate"])
        self.assertTrue(self.command("outbox")["messages"])

    def test_unrecognized_database_version_is_not_overwritten(self):
        self.command("init")
        path = self.root / "A/store/thinkrelay.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA user_version = 999")
        original = path.read_bytes()
        self.assertEqual(self.command("pending", expected=2)["reason"], "unsupported_ledger")
        self.command("init", expected=2)
        self.assertEqual(path.read_bytes(), original)
