"""Run recovery as separate short-lived processes against disposable, local Git projects."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import thinkrelay
from thinkrelay.continuity import audit
from thinkrelay.resume_demo import _event, _setup, _write, run


class ResumeCommands(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = home / "test tree"
        self.config, self.record = _setup(self.root, "codex")
        self.area = self.root / ".thinkrelay"
        self.store = self.area / "continuity"
        self.config_path = self.area / "boundary.json"
        self.env = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8",
                        PYTHONPATH=str(Path(thinkrelay.__file__).resolve().parents[1]))

    def call(self, stage, *, event=None, hook=False, expected=0, flags=()):
        message = _event(self.config, stage) if event is None else event
        raw = message if isinstance(message, bytes) else json.dumps(message).encode()
        command = [sys.executable, "-BPS", "-m", "thinkrelay", "continuity", "--stage", stage,
                   "--config", ".thinkrelay/boundary.json", *flags]
        if hook:
            command.append("--hook-output")
        proc = subprocess.run(command, input=raw, cwd=self.root, env=self.env,
                              capture_output=True, timeout=25)
        self.assertEqual(proc.returncode, expected, (proc.stdout[:200], proc.stderr[:200]))
        self.assertNotIn(b"do-not-copy", proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def history(self):
        return audit(store=self.store, binding=self.config["binding"], sequence=1,
                     boundary_id=self.config["boundary_id"])

    def test_manual_claude_post_is_not_a_delivery(self):
        self.config.update(trigger="manual", turn_id=None)
        self.config["binding"]["product"] = "claude"
        _write(self.config_path, self.config)
        for stage, key in [("pre", "custom_instructions"), ("post", "compact_summary")]:
            event = dict(_event(self.config, stage), **{key: "do-not-copy"})
            self.assertEqual(self.call(stage, event=event, hook=True), {})
        self.assertFalse(any(x["generated"] for x in self.history()))
        _write(self.area / "current.json", dict(self.record, decision_version=2, revoked=True))
        notice = self.call("resume", hook=True)["hookSpecificOutput"]
        self.assertEqual(notice["hookEventName"], "SessionStart")
        self.assertIn("remaining 0", notice["additionalContext"])
        self.assertIn("refreshed", notice["additionalContext"])
        self.assertEqual(self.call("resume", hook=True), {})
        history = self.history()
        self.assertEqual(sum(x["generated"] for x in history), 1)
        self.assertEqual(sum(x["stage"] == "output" for x in history), 1)
        self.assertTrue(all(x["delivery"] == x["decision"] == "unknown" for x in history))
        for file in self.store.iterdir():
            if file.is_file():
                self.assertNotIn(b"do-not-copy", file.read_bytes())

    def test_product_route_is_bound_separately_from_raw_input(self):
        event = _event(self.config, "pre")
        self.call("pre", event=event, flags=("--product", "claude"), expected=2)
        event.pop("product")
        self.call("pre", event=event, flags=("--product", "claude"), expected=2)
        self.call("pre", event=event, expected=2)
        self.assertEqual(self.call("pre", event=event, flags=("--product", "codex"),
                                   hook=True), {})
        event = _event(self.config, "resume")
        event.pop("product")
        event.pop("boundary_id")
        self.assertIn("hookSpecificOutput", self.call("resume", event=event,
                                                      flags=("--product", "codex"), hook=True))

    def test_unattended_without_post_and_then_late_session_start(self):
        self.call("pre")
        _write(self.area / "current.json",
               dict(self.record, used=1, run_version=2, completion_ref="done", pending=["check"]))
        result = self.call("unattended")
        self.assertEqual(result["status"], "refreshed")
        self.assertEqual(result["current"]["pending"], ["check"])
        self.assertEqual(result["current"]["remaining"], 0)
        self.assertFalse(result["execution_candidates"])
        late = self.call("resume")
        self.assertFalse(late["notify"])
        self.assertNotIn("current", late)

    def test_racing_processes_get_one_notification(self):
        self.call("pre")
        with ThreadPoolExecutor(3) as clients:
            results = list(clients.map(self.call, ["unattended", "resume", "resume"]))
        self.assertEqual(sum(r["notify"] for r in results), 1)
        self.assertEqual(sum("current" in r for r in results), 1)
        self.assertEqual(sum(x["stage"] == "output" for x in self.history()), 1)

    def test_run_progress_cannot_mask_an_unversioned_increase_in_permission(self):
        self.call("pre")
        path = self.area / "current.json"
        changed = dict(self.record, allowed=2, run_version=2, used=1, completion_ref="done")
        _write(path, changed)
        result = self.call("resume", expected=2)
        self.assertEqual(result["reason"], "version_conflict")
        self.assertFalse(result["notify"])
        self.assertNotIn("current", result)
        self.assertEqual(result["execution_candidates"], [])
        _write(path, dict(changed, decision_version=2))
        restored = self.call("unattended")
        self.assertEqual(restored["current"]["remaining"], 1)
        self.assertEqual(restored["current"]["completion_ref"], "done")
        self.assertEqual(sum(row["generated"] for row in self.history()), 1)

    def test_confirmed_completion_cannot_disappear_at_the_same_run_version(self):
        self.call("pre")
        path = self.area / "current.json"
        done = dict(self.record, run_version=2, used=1, completion_ref="R2")
        _write(path, done)
        self.call("post")
        _write(path, dict(done, completion_ref=None))
        self.assertEqual(self.call("resume", hook=True, expected=1), {})
        self.assertEqual(self.history()[-1]["reason"], "version_conflict")
        _write(path, done)
        self.assertEqual(self.call("unattended", expected=2)["reason"], "version_conflict")
        _write(path, dict(done, run_version=3))
        latest = self.call("resume")
        self.assertEqual(latest["current"]["completion_ref"], "R2")
        self.assertEqual(latest["current"]["remaining"], 0)
        self.assertEqual(sum(row["generated"] for row in self.history()), 1)

    def test_no_future_event_can_reuse_an_old_answer(self):
        self.call("pre")
        self.call("post")
        self.config.update(boundary_id="next", sequence=2, turn_id="turn-2")
        _write(self.config_path, self.config)
        missing = self.call("resume", expected=2)
        self.assertNotIn("current", missing)
        self.assertFalse(missing["notify"])

    def test_untrusted_event_cannot_cross_scope_or_trigger(self):
        self.call("pre")
        for stage, changes in [
            ("post", {"turn_id": "other"}), ("post", {"trigger": "manual"}),
            ("resume", {"source": "startup"}), ("resume", {"boundary_id": "old"}),
            ("resume", {"cwd": "/"}), ("resume", {"session_id": "do-not-copy"}),
            ("resume", {"agent_id": "child"}), ("resume", {"product": "claude"}),
        ]:
            with self.subTest(stage=stage, changes=changes):
                event = dict(_event(self.config, stage), **changes)
                reply = self.call(stage, event=event, expected=2)
                self.assertFalse(reply["notify"])
                self.assertNotIn("current", reply)
                self.assertEqual(self.call(stage, event=event, expected=1, hook=True), {})
        self.assertTrue(self.call("resume")["notify"])

    def test_untrusted_config_event_and_paths(self):
        for bad in (b'{"a":1,"a":2}', b'{"a":NaN}', b'x' * (1024 * 1024 + 1), b'{}'):
            self.call("pre", event=bad, expected=2)
        self.call("pre", flags=("--config", ".thinkrelay/boundary.json"), expected=2)
        self.call("pre", flags=("--stage", "post"), expected=2)
        self.config_path.chmod(0o644)
        self.call("pre", expected=2)
        _write(self.config_path, dict(self.config, root="/"))
        self.call("pre", expected=2)
        self.config_path.rename(self.area / "backup")
        self.config_path.symlink_to("backup")
        self.call("pre", expected=2)
        self.assertFalse(list(self.store.iterdir()))

    def test_same_git_status_changed_content_is_not_verified(self):
        path = self.root / "data.txt"
        path.write_bytes(b"abc")
        old = path.stat()
        self.call("pre")
        path.write_bytes(b"xyz")
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
        result = self.call("resume")
        self.assertEqual(result["status"], "refreshed")
        self.assertEqual(result["reason"], "dirty_changed")


class Demo(unittest.TestCase):
    def test_section_7_4(self):
        for product in ("codex", "claude"):
            with self.subTest(product=product):
                data = run(product=product)
                self.assertEqual(data["before"]["remaining"], 1)
                self.assertEqual(data["remaining"], 0)
                self.assertTrue(data["same_head"])
                self.assertEqual(data["other_session"], "session_mismatch")
                self.assertEqual(data["generated"], 1)
                self.assertEqual(data["emitted"], 1)
                self.assertEqual(data["delivery"], "unknown")
                self.assertEqual(data["execution_candidates"], [])

    def test_fixed_comparison(self):
        result = run(compare=True)
        scores = result["scores"]
        self.assertEqual(scores["no_additional_context"]["unknown"], 6)
        self.assertEqual(scores["saved_only"]["stale_positive"], 3)
        self.assertEqual(scores["reconciled"]["correct"], 6)
        self.assertEqual(scores["reconciled"]["stale_positive"], 0)
        self.assertEqual(result["scenarios"]["expired"]["status"], "fresh_only")
        self.assertEqual(result["scenarios"]["changing"]["status"], "retry")
        self.assertLessEqual(result["scenarios"]["changing"]["reads"], 20)
