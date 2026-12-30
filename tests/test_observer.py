"""Observer acceptance checks, all local, no service or account required."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import pty
import select
import sqlite3
import subprocess
import sys
import termios
import threading
import time
import unittest
from unittest.mock import patch

import test_hub
from thinkrelay import cli, hub, isolation, observer, observer_tui as tui
from thinkrelay.claude_failure import ClaudeFailure
from thinkrelay.validation import Hold


class Observer(unittest.TestCase):
    def setUp(self):
        self.case = test_hub.Workflow()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.root = self.case.root
        self.area = self.root / ".thinkrelay"
        self.flow = self.area / "artifacts/flow-ticket"
        self.run = self.area / "sessions/run-flow-ticket-briefs"

    def view(self, details=False):
        return observer.snapshot(self.root, "ticket", details=details)["flows"][0]

    def call(self, *args, code=0):
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(cli.main(["watch", *args]), code)
        return out.getvalue()

    def inventory(self):
        return {str(f): (f.stat().st_ctime_ns, f.read_bytes()) for f in self.area.rglob("*")
                if f.is_file()}

    def test_empty_progress_and_no_stdin(self):
        self.assertIn("依頼記録なし", self.call())
        info = dict(step="M01-01", request="demo", revision=1, phase="running", pending_reports=0)
        path = self.area / "state/progress.json"
        path.write_text(json.dumps(info))
        path.chmod(0o600)
        view = json.loads(self.call("--json"))
        self.assertFalse(view["launch_authorized"])
        self.assertEqual(view["progress"], info)
        self.assertEqual(view["flows"], [])
        self.assertNotIn("approval", json.dumps(view))
        path.write_text(json.dumps(dict(info, phase="private-content")))
        self.assertNotIn("private-content", self.call("--json", code=2))

    def terminal(self, *args):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        before = termios.tcgetattr(slave)
        env = dict(HOME=str(self.case.home), PATH="/usr/bin:/bin", LANG="C.UTF-8", TERM="xterm",
                   PYTHONPATH=str(Path(observer.__file__).parents[1]))
        child = subprocess.Popen([sys.executable, "-BPS", "-m", "thinkrelay", "watch", *args],
                                 cwd=self.root, env=env, stdin=slave, stdout=slave, stderr=slave)

        def close():
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            self.assertEqual(before, termios.tcgetattr(slave))
        self.addCleanup(close)
        return child, master

    def screen(self, child, master, expected):
        deadline = time.monotonic() + 6
        content = b""
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                content += os.read(master, 8192)
                if expected.encode() in content:
                    return content
            if child.poll() is not None:
                break
        self.fail("expected screen was not displayed")

    def test_separate_terminal_tracks_owner_and_q_never_stops_work(self):
        ready, release = threading.Event(), threading.Event()

        def wait(item, prompt, check, authorize):
            if item["role"] == "hub":
                ready.set()
                self.assertTrue(release.wait(timeout=12))
            return self.case.exchange(item, prompt, check, authorize)

        with patch.object(isolation, "exchange", side_effect=wait), ThreadPoolExecutor(1) as pool:
            running = pool.submit(self.case.start)
            try:
                self.assertTrue(ready.wait(10))
                child, master = self.terminal("--request-id", "ticket")
                self.screen(child, master, "Hub 稼働中")
                os.write(master, b"q")
                self.assertEqual(child.wait(timeout=5), 0)
                self.assertFalse(running.done())
            finally:
                release.set()
            self.assertTrue(running.result(timeout=10)["complete"])
        child, master = self.terminal("--request-id", "ticket", "--details")
        self.screen(child, master, "write it")
        child.terminate()
        self.assertEqual(child.wait(timeout=5), 0)
        self.assertEqual(len(self.case.calls), 4)
        self.assertFalse((self.flow / "revoked").exists())

    def test_no_authority_or_implicit_details(self):
        for args in (("--approve", "private"), ("--request-id", "../private"), ("--details",),
                     ("--json", "--request-id", "ticket", "--details"), ("--once", "--once"),
                     ("--request-id", "ticket", "--request-id", "private")):
            self.assertNotIn("private-content", self.call(*args, code=2))
        self.assertIn("unverified", self.call("--request-id", "ticket", "--json", code=2))

    def test_reopen_after_review_is_read_only(self):
        self.case.revise = True
        self.case.start()
        before = self.inventory()
        with (patch.object(sqlite3, "connect", side_effect=AssertionError),
              patch.object(fcntl, "flock", side_effect=AssertionError),
              patch.object(isolation, "exchange", side_effect=AssertionError)):
            data = self.view()
            self.assertEqual(data["status"], "reported")
            self.assertEqual(data["tests"], [True, True])
            rows = data["stages"]
            self.assertEqual([r["stage"] for r in rows], list(observer.STAGES))
            self.assertEqual([rows[i]["verdict"] for i in (3, 5)], ["reject", "pass"])
            self.assertEqual({r["observation"] for r in rows}, {"thread", "request"})
            text = self.call("--once") + self.call("--json")
            for secret in ("write it", "returns zero", "def inc", "increment by one", "approval",
                           str(self.root), "feature.py", "session_digest", "\x1b"):
                self.assertNotIn(secret, text)
            self.assertIn("差し戻し", text)
            private = self.view(True)["stages"]
            self.assertEqual(private[0]["briefs"]["implementation"], "write it")
            self.assertEqual(private[3]["finding"], "returns zero")
        self.assertEqual(before, self.inventory())

    def test_diagnostics_and_no_retry(self):
        def stop(item, prompt, check, authorize):
            authorize()
            raise ClaudeFailure("claude_protocol", "response", "tools")

        with patch.object(isolation, "exchange", side_effect=stop) as called:
            with self.assertRaises(ClaudeFailure):
                self.case.start()
            state = self.view()
            self.assertEqual(state["status"], "hold")
            self.assertEqual(state["stages"][0]["diagnostic"]["remote_delivery"], "unknown")
            text = self.call("--once")
            self.assertIn("response / tools", text)
            self.assertIn("再送せず", text)
            called.assert_called_once()
        hub.status(self.root, "ticket", stop=True)
        self.assertEqual(self.view()["status"], "revoked")

    def test_preflight_login_failure_is_not_a_remote_rejection(self):
        error = ClaudeFailure("claude_auth_unverified", "auth", "account")
        with patch.object(isolation, "exchange", side_effect=error) as called:
            with self.assertRaises(ClaudeFailure):
                self.case.start()
            text = self.call("--once")
            self.assertIn("認証確認で停止", text)
            self.assertIn("課題は未送信", text)
            self.assertNotIn("認証拒否", text)
            self.assertNotIn("外部到達不明", text)
            called.assert_called_once()

    def test_authentication_rejection_does_not_imply_non_delivery(self):
        def fail(item, prompt, check, authorize):
            authorize()
            raise ClaudeFailure("claude_protocol", "response",
                                "after_init_api_retry_http_401_authentication_failed")

        with patch.object(isolation, "exchange", side_effect=fail) as called:
            with self.assertRaises(ClaudeFailure):
                self.case.start()
            for text in (self.call("--once"), self.call("--request-id", "ticket", "--feed")):
                self.assertIn("認証拒否", text)
                self.assertIn("外部到達不明", text)
                self.assertNotIn("課題は未送信", text)
                self.assertIn("再送不可", text)
            called.assert_called_once()

    def test_final_rejection_is_not_missing_work(self):
        self.case.revise = True

        def reject_again(item, *args):
            result = self.case.exchange(item, *args)
            if item["run_id"].endswith("review-1"):
                result["output"] = json.dumps(dict(verdict="reject", finding="second issue"))
            return result

        with patch.object(isolation, "exchange", side_effect=reject_again):
            with self.assertRaisesRegex(Hold, "review_rejected"):
                self.case.start()
        before = self.inventory()
        self.assertEqual(hub.status(self.root, "ticket")["unconfirmed"], [])
        flow = self.view()
        self.assertEqual(flow["status"], "hold")
        self.assertTrue(flow["review_limit_reached"])
        self.assertEqual(flow["tests"], [True, True])
        self.assertTrue(all(s["state"] == "collected" for s in flow["stages"]))
        text = self.call("--once")
        self.assertIn("未回収 0 件", text)
        self.assertIn("審査否決・修正上限", text)
        self.assertIn("本人判断", text)
        self.assertNotIn("second issue", text)
        self.assertNotIn("未完了・稼働未確認", text)
        private = observer.snapshot(self.root, "ticket", details=True)
        self.assertIn("最終指摘 › second issue", tui.frame(private, 0, 95, 12, details=True)[0])
        self.assertEqual(before, self.inventory())
        with patch.object(observer.observer_signals, "running", return_value=True):
            self.assertEqual(self.view()["status"], "running")
        with patch.object(observer.observer_signals, "running", return_value=None):
            self.assertEqual(self.view()["status"], "unconfirmed")
            self.assertFalse(tui._replayable(observer.snapshot(self.root, "ticket")))
        evidence = self.flow / "test-1"
        evidence.rename(self.flow / "saved-test")
        self.assertNotIn("review_limit_reached", self.view())
        (self.flow / "saved-test").rename(evidence)
        hub.status(self.root, "ticket", stop=True)
        self.assertEqual(self.view()["status"], "revoked")
        self.assertNotIn("review_limit_reached", self.view())

    def test_replay_only_reveals_collected_details_and_stops_on_revocation(self):
        self.case.start()
        view = observer.snapshot(self.root, "ticket", details=True)
        flow = view["flows"][0]
        self.assertTrue(tui._replayable(view))
        first = tui.frame(view, 0, 110, 70, details=True, replay=1)[0]
        self.assertIn("記録再生", first)
        self.assertNotIn("write it", first)
        self.assertNotIn("feature.py", first)
        last = tui.frame(view, 0, 110, 70, details=True, replay=len(flow["events"]))[0]
        self.assertIn("再生終了", last)
        self.assertIn("write it", last)
        self.assertIn("feature.py", last)
        self.assertNotIn("def inc", last)
        for status in ("running", "unverified", "revoked", "hold"):
            self.assertFalse(tui._replayable(dict(view, flows=[dict(flow, status=status)])))
        self.assertFalse(tui._replayable(dict(view, stopped=True)))
        self.assertFalse(tui._replayable(dict(view, flows=[flow, flow])))

    def test_feed_is_read_only_deduplicated_and_ends_with_the_flow(self):
        self.case.start()
        before = self.inventory()
        view = observer.snapshot(self.root, "ticket")
        flow = view["flows"][0]
        initial = dict(view, flows=[dict(flow, status="running", events=flow["events"][:2])])
        with (patch.object(tui, "snapshot", side_effect=[initial, initial, view]) as reads,
              patch.object(tui.time, "sleep"), patch.object(isolation, "exchange", side_effect=AssertionError)):
            text = self.call("--feed", "--request-id", "ticket")
        self.assertEqual(reads.call_count, 3)
        self.assertEqual(text.count("開始・送信未確認"), 4)
        self.assertIn("回収 4/4", text)
        for secret in ("write it", "feature.py", "def inc", "increment by one", "\x1b"):
            self.assertNotIn(secret, text)
        for args in ([], ["--request-id", "ticket", "--details"], ["--request-id", "ticket", "--json"],
                     ["--request-id", "ticket", "--once"], ["--request-id", "ticket", "--feed"]):
            self.call("--feed", *args, code=2)
        self.assertEqual(before, self.inventory())

    def test_replay_and_trace_keyboard_controls_never_relaunch(self):
        self.case.start()
        before = self.inventory()
        child, master = self.terminal("--request-id", "ticket", "--details")
        self.screen(child, master, "完了報告あり")
        for key, expected in ((b"t", "履歴"), (b"r", "記録再生"), (b" ", "Space 再開"),
                              (b"r", "完了報告あり")):
            os.write(master, key)
            self.screen(child, master, expected)
        os.write(master, b"q")
        self.assertEqual(child.wait(timeout=5), 0)
        self.assertEqual(before, self.inventory())
        self.assertEqual(len(self.case.calls), 4)

    def test_role_feeds_separate_sessions_and_keep_corrections(self):
        self.case.revise = True
        self.case.start()
        before = self.inventory()
        args = ("--request-id", "ticket", "--feed", "--role")
        for role, stages, count, excluded in (
            ("hub", ["Hub / 分担", "隔離テスト", "修正版テスト"], 1, "Spoke"),
            ("test", ["Spoke / テスト"], 1, "Spoke / 実装"),
            ("implementation", ["Spoke / 実装", "Spoke / 修正"], 2, "Reviewer"),
            ("reviewer", ["Reviewer / 審査", "Reviewer / 再審査"], 2, "Spoke"),
        ):
            text = self.call(*args, role)
            for name in stages:
                self.assertIn(name, text)
            self.assertNotIn(excluded, text)
            self.assertEqual(text.count("観測・"), count)
            self.assertEqual(text.count("指定  "), count)
            self.assertIn(f"{role}  回収 {count}/{count}", text)
            for secret in ("write it", "returns zero", "def inc", "feature.py"):
                self.assertNotIn(secret, text)
        self.call("--role", "hub", code=2)
        self.call(*args, "test", "--role", "hub", code=2)
        self.call(*args, "../other", code=2)
        self.assertEqual(before, self.inventory())

    def test_live_parallel_and_close_before_hub(self):
        entered = threading.Barrier(3, timeout=10)
        release = threading.Event()

        def gated(item, prompt, check, authorize):
            if item["role"] in ("implementation", "test"):
                if item["role"] == "test":
                    check.login_wait()
                else:
                    check(starting=True)
                entered.wait()
                self.assertTrue(release.wait(10))
            return self.case.exchange(item, prompt, check, authorize)

        with patch.object(isolation, "exchange", side_effect=gated), ThreadPoolExecutor(1) as pool:
            running = pool.submit(self.case.start)
            try:
                entered.wait()
                state = self.view()
                self.assertEqual(state["status"], "unconfirmed")
                self.assertEqual([r["state"] for r in state["stages"]],
                                 ["collected", "preflight", "login_wait", "pending"])
                self.assertIsNone(state["stages"][1]["observation"])
                self.assertIn("ログイン利用待ち", self.call("--once"))
                private = observer.snapshot(self.root, "ticket", details=True)
                text = tui.frame(private, 0, 110, 45, details=True)[0]
                self.assertIn("提出予定 › feature.py", text)
                self.assertIn("分担文 › write it", text)
                self.assertNotIn("提出 › feature.py", text)
            finally:
                release.set()
            self.assertTrue(running.result(timeout=10)["complete"])
        self.assertEqual(len(self.case.calls), 4)
        self.assertEqual(self.view()["status"], "reported")

    def test_old_ambiguous_hold_never_promoted(self):
        self.case.lose = "reviewer"
        with self.assertRaises(Hold):
            self.case.start()
        self.assertEqual(self.view()["status"], "hold")
        self.assertNotIn("diagnostic", self.view()["stages"][-1])
        self.assertNotIn("未送信", self.call("--once"))
        self.assertEqual(len(self.case.calls), 4)

    def test_reject_control_sequences_and_private_values(self):
        for bad in ("\x1b[1mhidden", "sk-example", "x\u202ey", "/home/me", "token=value",
                    "https://example.invalid", "a"*80):
            self.assertEqual(observer._message(bad), "［非表示］")
        self.assertEqual(observer._message("test\nthis"), "test this")
        self.case.start()
        record = self.flow / "done-review-0"
        record.write_bytes(b'{"untrusted":"\\u001b[2J"}')
        self.assertEqual(self.view(), dict(request_id="ticket", status="unverified"))
        self.assertNotIn("untrusted", self.call("--json", code=2))

    def test_untrusted_flow_and_torn_writes(self):
        self.case.start()
        (self.area / "artifacts/flow-wrong").symlink_to(self.flow)
        self.assertEqual(observer.snapshot(self.root, "wrong")["flows"][0]["status"], "unverified")
        self.assertIn("依頼一覧", self.call("--once", code=2))
        self.assertEqual(self.view()["status"], "reported")
        record = self.flow / "plan"
        saved = record.read_bytes()
        for payload in (b"", b"[]", saved[:-1], saved.replace(b"high", b"\x1b[2J")):
            record.write_bytes(payload)
            self.assertEqual(self.view()["status"], "unverified")
        record.write_bytes(saved)
        self.assertEqual(self.view()["status"], "reported")
        record.chmod(0o640)
        self.assertEqual(self.view()["status"], "unverified")

    def test_stop_and_wrong_checkout(self):
        self.case.start()
        (self.area / "state/STOP").touch()
        self.assertTrue(observer.snapshot(self.root)["stopped"])
        self.assertIn("案件停止", self.call("--once"))
        (self.area / "binding.json").write_bytes(b"{}")
        self.assertNotIn("ticket", self.call("--json", code=2))

    def test_report_must_correspond_to_observations(self):
        self.case.start()
        report = self.flow / "report"
        record = json.loads(report.read_bytes())
        record["observations"]["test"]["observed"]["model"] = "untrusted-value"
        report.write_text(json.dumps(record))
        self.assertEqual(self.view()["status"], "unverified")
        self.assertNotIn("untrusted-value", self.call("--json", code=2))

    def test_narrow_screen_scroll_and_resize(self):
        self.case.start()
        view = observer.snapshot(self.root)
        top, index = tui.frame(view, -1, 28, 9, color=False)
        self.assertEqual(index, 0)
        end, index = tui.frame(view, 999, 28, 9, color=False)
        self.assertGreater(index, 0)
        self.assertNotEqual(top, end)
        for screen in (top, end):
            self.assertEqual(len(screen.splitlines()), 9)
            for line in screen.splitlines():
                self.assertEqual(list(tui._wrap(line, 27)), [line])
        self.assertEqual(tui.frame(view, index, 160, 99)[1], 0)


if __name__ == "__main__":
    unittest.main()
