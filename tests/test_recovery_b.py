"""Process-level checks for M02-03. Only the disposable worker terminates itself."""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import thinkrelay
from thinkrelay import Ledger
from thinkrelay.validation import Refusal


def read(root, name):
    return json.loads((root / f"{name}.json").read_text(encoding="utf-8"))


def receipt(dispatch):
    # Deliberately non-idempotent stand-in for the external system.
    with Path("receipts").open("a", encoding="utf-8") as stream:
        stream.write(dispatch["dispatch_id"] + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return "run-1"


def worker(stop_at):
    def checkpoint(stage):
        if stage == stop_at:
            os.kill(os.getpid(), signal.SIGKILL)

    root = Path.cwd().parent
    if stop_at == "withdraw":
        # Try to commit immediately. A busy database is distinguishable from success.
        connect = sqlite3.connect
        with patch("sqlite3.connect", side_effect=lambda *a, **kw: connect(*a, **{**kw, "timeout": 0})):
            try:
                Ledger(read(root, "registry"), read(root, "hub")).withdraw("demo-1")
            except Refusal as error:
                if not isinstance(error.__cause__, sqlite3.OperationalError):
                    raise
                if error.__cause__.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                    raise
                print("busy")
            else:
                print("withdrawn")
        return
    ledger = Ledger(read(root, "registry"), read(root, "hub"), checkpoint=checkpoint)
    if stop_at == "race":
        if sys.stdin.buffer.read(1) != b"x":
            raise RuntimeError("worker not released")
    try:
        ledger.start("d-1", receipt, cost=0)
    except Refusal:
        if stop_at == "race":
            return
        raise
    if stop_at == "after_result":
        ledger.receive({
            **read(root, "dispatch"), "message_id": "m-3", "kind": "result",
            "sender": "s", "recipient": "h", "reply_to": "m-2",
            "payload": {"run_id": "run-1", "evidence_ref": "result-1",
                        "artifact_ref": "output-1", "target_sha": "b" * 40},
        }, read(root, "spoke"))


class RestartTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = tmp / "demo"
        self.script = Path(__file__).resolve()
        prepare = self.script.parents[1] / "examples" / "prepare_demo.py"
        subprocess.run([sys.executable, "-IB", str(prepare), str(self.root)], check=True)
        self.env = dict(os.environ, PYTHONPATH=str(Path(thinkrelay.__file__).resolve().parents[1]))
        self.enterContext(chdir(self.root / "A"))
        original = Ledger(read(self.root, "registry"), read(self.root, "hub"), create=True)
        original.receive(read(self.root, "request"), read(self.root, "partner"))
        original.receive(read(self.root, "dispatch"), read(self.root, "hub"))

    def reopen(self):
        return Ledger(read(self.root, "registry"), read(self.root, "hub"))

    def start_worker(self, stage):
        proc = subprocess.Popen(
            [sys.executable, "-BPS", str(self.script), stage], env=self.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        return self.enterContext(proc)

    def finish(self, proc, expected):
        try:
            stdout, stderr = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        self.assertEqual(proc.returncode, expected, stderr.decode())
        return stdout.decode().strip()

    def crash_and_resume(self, stage, expected, starts):
        self.finish(self.start_worker(stage), -signal.SIGKILL)
        ledger = self.reopen()
        ledger.recover()
        ledger.recover()
        status = ledger.status("demo-1")
        self.assertFalse(status["complete"])
        self.assertEqual(status["tasks"][0]["state"], expected)
        self.assertEqual(len(status["tasks"]), 1)
        self.assertTrue(ledger.outbox())
        if expected == "reported":
            self.assertEqual(status["tasks"][0]["artifact_ref"], "output-1")
        if expected == "assigned":
            ledger.start("d-1", receipt, cost=0)
            starts += 1
        else:
            with self.assertRaises(Refusal):
                ledger.start("d-1", receipt, cost=0)
        calls = Path("receipts").read_text().splitlines() if Path("receipts").exists() else []
        self.assertEqual(calls, ["d-1"] * starts)
        db = sqlite3.connect("file:store/thinkrelay.sqlite3?mode=ro", uri=True)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_before_claim(self):
        self.crash_and_resume("before_claim", "assigned", 0)

    def test_after_claim_without_external_receipt(self):
        self.crash_and_resume("after_claim", "unknown", 0)

    def test_after_launch_before_evidence_commit(self):
        self.crash_and_resume("after_launch", "unknown", 1)

    def test_after_result_before_verification(self):
        self.crash_and_resume("after_result", "reported", 1)

    def test_discovery_survives_lost_notifications_and_sent_ack(self):
        ledger = self.reopen()
        for reply in ledger.outbox():
            ledger.mark_sent(reply["message_id"])
        self.assertEqual(self.reopen().outbox(), [])
        pending = self.reopen().pending()
        self.assertEqual([r["request_id"] for r in pending], ["demo-1"])
        self.assertEqual(pending[0]["tasks"][0]["dispatch_id"], "d-1")
        ledger.withdraw("demo-1")
        self.assertEqual(self.reopen().pending(), [])

    def test_withdrawal_between_claim_and_launch(self):
        def withdraw(stage):
            if stage == "after_claim":
                self.reopen().withdraw("demo-1")

        ledger = Ledger(read(self.root, "registry"), read(self.root, "hub"), checkpoint=withdraw)
        with self.assertRaises(Refusal):
            ledger.start("d-1", receipt, cost=0)
        self.assertTrue(self.reopen().status("demo-1")["withdrawn"])
        self.assertFalse(Path("receipts").exists())

    def test_withdrawal_cannot_commit_inside_final_launch_window(self):
        outcomes = []

        def launch(dispatch):
            outcomes.append(self.finish(self.start_worker("withdraw"), 0))
            return receipt(dispatch)

        ledger = self.reopen()
        ledger.start("d-1", launch, cost=0)
        self.assertEqual(outcomes, ["busy"])
        self.assertEqual(self.finish(self.start_worker("withdraw"), 0), "withdrawn")
        self.assertTrue(ledger.status("demo-1")["withdrawn"])
        self.assertEqual(Path("receipts").read_text().splitlines(), ["d-1"])

    def test_replaced_owner_between_claim_and_launch(self):
        registry = read(self.root, "registry")
        hub = read(self.root, "hub")

        def replace(stage):
            if stage == "after_claim":
                updated = read(self.root, "registry")
                project = updated["projects"]["A"]
                project["members"]["s"]["generation"] = 3
                project["task"]["generation"] = 3
                Ledger(updated, hub)

        ledger = Ledger(registry, hub, checkpoint=replace)
        with self.assertRaises(Refusal):
            ledger.start("d-1", receipt, cost=0)
        self.assertFalse(Path("receipts").exists())

    def test_two_hub_processes_can_only_start_once(self):
        first, second = self.start_worker("race"), self.start_worker("race")
        for proc in (first, second):
            proc.stdin.write(b"x")
            proc.stdin.flush()
        for proc in (first, second):
            self.finish(proc, 0)
        self.assertEqual(Path("receipts").read_text().splitlines(), ["d-1"])
        self.assertEqual(self.reopen().status("demo-1")["tasks"][0]["state"], "running")


if __name__ == "__main__":
    worker(sys.argv[1])
