"""The optional local session interface must fail closed on old or invalid replies."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import thinkrelay
from thinkrelay.cli import _arguments, _decode
from thinkrelay.demo_exchange import session_exchange
from thinkrelay.validation import Hold


class SessionExchange(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(chdir(root))
        self.room = Path(root, "demo-test")
        package = Path(thinkrelay.__file__).resolve().parents[1]
        self.env = dict(PATH=os.defpath, PYTHONPATH=str(package), LANG="C.UTF-8")
        self.command = [sys.executable, "-BPS", "-m", "thinkrelay", "demo"]

    def request(self, stage):
        path = self.room / (stage + ".request.json")
        limit = time.monotonic() + 10
        while not path.exists() and time.monotonic() < limit:
            time.sleep(0.005)
        return json.loads(path.read_bytes())

    def reply(self, stage, data):
        pending = self.room / (stage + ".part")
        pending.write_bytes(data)
        pending.rename(self.room / (stage + ".reply.json"))

    def test_concurrent_reverse_order_in_another_cwd(self):
        with session_exchange("demo-test", _decode) as ask, ThreadPoolExecutor(2) as pool:
            Path("elsewhere").mkdir()
            with chdir("elsewhere"):
                stages = ("aggregate", "tests")
                calls = {k: pool.submit(ask, k, {"task": k}) for k in stages}
                sent = {k: self.request(k) for k in stages}
                self.assertNotEqual(sent["aggregate"]["ticket"], sent["tests"]["ticket"])
                for k in reversed(stages):
                    question = sent[k]
                    self.assertEqual(question.pop("payload"), {"task": k})
                    self.reply(k, json.dumps(dict(question, answer={"done": k})).encode())
                    self.assertEqual(calls[k].result(), {"done": k})
                self.assertFalse(list(Path.cwd().iterdir()))
            self.assertEqual(self.room.stat().st_mode & 0o077, 0)

    def test_duplicate_stage_aborts_even_if_worker_catches_exception(self):
        with self.assertRaisesRegex(Hold, "incomplete_demo_exchange"):
            with session_exchange("demo-test", _decode) as ask:
                (self.room / "tests.request.json").write_bytes(b"old")
                with self.assertRaises(Hold):
                    ask("tests", {})
                self.assertEqual((self.room / "tests.request.json").read_bytes(), b"old")

    def test_mailbox_cannot_be_reused_or_redirected(self):
        Path("existing").mkdir()
        self.room.symlink_to("existing")
        for name in ("demo-test", "../demo-test", "/tmp/demo-test", ".git", "demo-../room"):
            with self.subTest(name=name), self.assertRaises(Hold):
                with session_exchange(name, _decode):
                    self.fail("unsafe mailbox accepted")
        self.assertEqual(list(Path("existing").iterdir()), [])

    def test_missing_reply_and_invalid_stage(self):
        with self.assertRaisesRegex(Hold, "missing_demo_reply"):
            with session_exchange("demo-test", _decode, timeout=0) as ask:
                with self.assertRaisesRegex(Hold, "invalid_demo_stage"):
                    ask("../reply", {})
                ask("review1", {})

    def test_bad_replies_do_not_satisfy_assignment(self):
        for i, data in enumerate((
            b'{"stage":"tests","ticket":"previous","answer":{}}',
            b'{"stage":"tests","ticket":"x","answer":{},"answer":{}}',
            b'{"answer":NaN}', b'[1]', b'\xff', b'x' * 65537, b'[' * 2000,
        )):
            name = f"demo-test{i}"
            with self.subTest(i=i), self.assertRaises(Hold):
                with session_exchange(name, _decode) as ask:
                    Path(name, "tests.reply.json").write_bytes(data)
                    ask("tests", {})

    def test_non_regular_or_aliased_reply(self):
        Path("keep").write_bytes(b"unchanged")
        operations = (lambda p: p.symlink_to("../keep"), lambda p: p.hardlink_to("keep"),
                      os.mkfifo, lambda p: p.mkdir())
        for i, op in enumerate(operations):
            name = f"demo-test{i}"
            with self.subTest(i=i), self.assertRaises(Hold):
                with session_exchange(name, _decode) as ask:
                    op(Path(name, "fix.reply.json"))
                    ask("fix", {})
            self.assertEqual(Path("keep").read_bytes(), b"unchanged")

    def test_ambiguous_cli_stops_before_opening_mailbox(self):
        for args in (["--pending", "--pending"], ["--details", "--details"],
                     ["--exchange", "demo-test", "--pending"],
                     ["--exchange", "demo-test", "--exchange", "demo-2"],
                     ["--exc", "demo-test"], ["--registry", "demo-test"]):
            with self.subTest(args=args), self.assertRaises(Hold):
                _arguments(["demo", *args])
        self.assertFalse(self.room.exists())

    def test_cli_does_not_substitute_synthetic_work_for_stale_session(self):
        command = [*self.command, "--exchange", "demo-test"]
        with subprocess.Popen(command, env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as process:
            try:
                a, b = self.request("aggregate"), self.request("tests")
                self.assertEqual(a["payload"]["request_id"], b["payload"]["request_id"])
                self.assertNotEqual(a["payload"]["run_id"], b["payload"]["run_id"])
                self.reply("tests", json.dumps(dict(stage="tests", ticket=a["ticket"],
                                                    answer={})).encode())
                stdout, stderr = process.communicate(timeout=15)
            finally:
                if process.poll() is None:
                    process.kill()
        self.assertEqual(process.returncode, 2, stderr)
        self.assertEqual(stderr, b"")
        outcome = json.loads(stdout)
        self.assertEqual(outcome["decision"], "hold")
        self.assertNotIn("complete", outcome)
        self.assertNotIn(a["ticket"].encode(), stdout)
        self.assertFalse((self.room / "review1.request.json").exists())

    def test_cli_summary_keeps_changes_and_outstanding_decisions(self):
        proc = subprocess.run(self.command, env=self.env, capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        summary = json.loads(proc.stdout)
        self.assertTrue(summary["complete"])
        self.assertIn("空配列".encode(), proc.stdout)
        self.assertEqual(summary["reports"], 1)
        self.assertEqual(set(summary["changes"]), {"defect", "correction"})
        self.assertEqual(set(summary["decisions_needed"]), {"merge", "push"})
        self.assertFalse(summary["merge_authorized"] or summary["push_authorized"])
        self.assertNotIn("report", summary)
        self.assertEqual(list(Path.cwd().iterdir()), [])
