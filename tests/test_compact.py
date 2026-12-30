"""M03 の合成イベントと独立したローカル Git 原本。製品やフックは起動しない。"""

from contextlib import chdir
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from thinkrelay.compact import normalize, read_current
from thinkrelay.validation import Hold


class EventTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))

    def check(self, product="codex", stage="pre", name="PreCompact", **extra):
        binding = dict(project_id="demo", repo_id="repo", worktree_id="main",
                       product=product, session_id="session-1")
        event = dict(product=product, session_id="session-1", cwd=str(self.root),
                     hook_event_name=name, **extra)
        self.assertIsNone(normalize(root=self.root, binding=binding, event=event,
                                    stage=stage, boundary_id="boundary-1"))

    def test_manual_and_auto_for_both_products(self):
        for stage, hook in (("pre", "PreCompact"), ("post", "PostCompact")):
            for trigger in ("manual", "auto"):
                with self.subTest(stage=stage, trigger=trigger):
                    self.check("codex", stage, hook, trigger=trigger, turn_id="turn", transcript_path=None)
                    self.check("claude", stage, hook, trigger=trigger)
                    self.check("claude", stage, hook, trigger=trigger, prompt_id="prompt",
                               boundary_id="boundary-1", custom_instructions="private")

    def test_resume_and_unattended(self):
        for product in ("claude", "codex"):
            self.check(product, "resume", "SessionStart", source="compact")
            self.check(product, "resume", "PreToolUse", tool_name="test", tool_input={"path": "/unsafe"})
            self.check(product, "resume", "UserPromptSubmit", prompt="private")
            self.check(product, "unattended", "UnattendedResume")

    def test_ignored_text_and_paths_are_never_opened(self):
        with patch("builtins.open", wraps=open) as opened:
            self.check("claude", "post", "PostCompact", trigger="auto", compact_summary="private",
                       transcript_path="/unexpected/transcript")
        self.assertEqual({call.args[0] for call in opened.call_args_list}, {"/proc/self/mountinfo"})

    def test_wrong_event_or_missing_trigger(self):
        for args in [
            ("codex", "resume", "SessionStart", {"source": "startup"}),
            ("claude", "resume", "SessionStart", {}),
            ("codex", "pre", "PreCompact", {"trigger": "auto"}),
            ("codex", "post", "PostCompact", {"trigger": "manual", "turn_id": ""}),
            ("claude", "pre", "PreCompact", {"trigger": "unknown"}),
            ("claude", "post", "PostCompact", {}),
            ("claude", "post", "PreCompact", {"trigger": "manual"}),
            ("claude", "resume", "Stop", {}),
            ("codex", "unattended", "SessionStart", {"source": "compact"}),
            ("claude", "resume", "UnattendedResume", {}),
            ("codex", "pre", "PreCompact", {"trigger": "auto", "prompt_id": "wrong"}),
        ]:
            with self.subTest(args=args), self.assertRaises(Hold):
                self.check(*args[:3], **args[3])

    def test_actual_cwd_must_match_even_when_event_and_binding_agree(self):
        other = self.root / "other"
        other.mkdir()
        with chdir(other), self.assertRaises(Hold) as caught:
            self.check("codex", "resume", "SessionStart", source="compact")
        self.assertEqual(caught.exception.args[0], "cwd_mismatch")

    def test_mismatches_and_child_sessions(self):
        binding = dict(project_id="demo", repo_id="repo", worktree_id="main",
                       product="codex", session_id="session-1")
        event = dict(product="codex", session_id="session-1", cwd=str(self.root),
                     hook_event_name="SessionStart", source="compact")
        invalid = [dict(session_id="other"), dict(product="claude"), dict(product=None),
                   dict(cwd=str(self.root) + "/."), dict(project_id="other"), dict(repo_id="other"),
                   dict(worktree_id="other"), dict(boundary_id="old"), dict(boundary_id=None),
                   dict(agent_id="child"), dict(parent_session_id="parent"), dict(agent_type="worker"),
                   dict(subagent_id="child"), dict(parent_thread_id="parent"), dict(is_subagent=True),
                   dict(thread_id="other"), dict(future_field="private")]
        for wrong in invalid:
            with self.subTest(wrong=wrong), self.assertRaises(Hold) as caught:
                normalize(root=self.root, binding=binding, boundary_id="boundary-1",
                          stage="resume", event=dict(event, **wrong))
            self.assertNotIn("private", str(caught.exception))
        for boundary in (None, "", 1, True, "../old"):
            with self.subTest(boundary=boundary), self.assertRaises(Hold):
                normalize(root=self.root, binding=binding, boundary_id=boundary, stage="resume", event=event)


class CurrentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.git("init", "-q", "--template=", "--object-format=sha1", "--initial-branch=main")
        self.item = self.root / "item"
        self.item.write_bytes(b"base")
        self.git("add", "--", "item")
        self.git("commit", "-qm", "base")
        self.area = self.root / ".thinkrelay"
        self.area.mkdir(mode=0o700)
        self.file = self.area / "current.json"
        self.record = dict(decision_ref="DEMO-D1", task_ref="DEMO-T1", decision_version=1,
                           allowed=1, revoked=False, run_version=1, used=0, completion_ref=None,
                           pending=["msg1"], context_refs=["context1"])
        self.file.write_text(json.dumps(self.record))

    def git(self, *args):
        env = dict(PATH=os.defpath, LANG="C.UTF-8", GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                        "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid", *args],
                       env=env, cwd=self.root, stdin=subprocess.DEVNULL, check=True, timeout=10)

    def test_unpopulated_gitlink_does_not_read_another_project(self):
        self.git("update-index", "--add", "--cacheinfo", "160000," + "a" * 40 + ",vendor/repo")
        with self.assertRaisesRegex(Hold, "submodule_changed"):
            read_current(self.root)
        self.git("commit", "-qm", "Pin a dependency")
        before = read_current(self.root)
        dep = self.root / "vendor/repo"
        dep.mkdir(parents=True)
        self.assertEqual(read_current(self.root), before)
        (dep / "file").write_bytes(b"not a declared input")
        with self.assertRaisesRegex(Hold, "populated_submodule"):
            read_current(self.root)
        self.git("update-index", "--cacheinfo", "160000," + "b" * 40 + ",vendor/repo")
        with self.assertRaisesRegex(Hold, "submodule_changed"):
            read_current(self.root)

    def test_gitlink_replaced_by_symlink_or_regular_ancestor(self):
        self.git("update-index", "--add", "--cacheinfo", "160000," + "a" * 40 + ",vendor/repo")
        self.git("commit", "-qm", "Pin a dependency")
        vendor = self.root / "vendor"
        vendor.write_bytes(b"changed")
        with self.assertRaisesRegex(Hold, "submodule_path_changed"):
            read_current(self.root)
        vendor.rename(self.root / "old")
        vendor.mkdir()
        (vendor / "repo").symlink_to(self.area, target_is_directory=True)
        with self.assertRaisesRegex(Hold, "unsafe_source"):
            read_current(self.root)

    def test_current_reads_updates_even_with_same_head(self):
        before = read_current(self.root)
        for change in [dict(run_version=2, used=1, completion_ref="DEMO-R1"),
                       dict(decision_version=2, revoked=True), dict(context_refs=["context2"]),
                       dict(pending=["msg1", "msg2"])]:
            with self.subTest(change=change):
                self.file.write_text(json.dumps(dict(self.record, **change)))
                self.assertEqual(read_current(self.root), dict(before, **change))

    def test_staged_and_working_bytes_are_independent(self):
        clean = read_current(self.root)
        self.item.write_bytes(b"new1")
        info = self.item.stat()
        first = read_current(self.root)
        self.item.write_bytes(b"new2")
        os.utime(self.item, ns=(info.st_atime_ns, info.st_mtime_ns))
        second = read_current(self.root)
        self.git("add", "--", "item")
        staged = read_current(self.root)
        self.item.write_bytes(b"base")
        only_staged = read_current(self.root)
        versions = (clean, first, second, staged, only_staged)
        self.assertEqual(len({v["dirty"] for v in versions}), len(versions))
        self.assertEqual(len({v["head"] for v in versions}), 1)

    def test_untracked_and_private_files(self):
        before = read_current(self.root)
        (self.area / "audit").write_bytes(b"private")
        self.assertEqual(before, read_current(self.root))
        other = self.root / "other"
        other.mkdir()
        (other / "new").write_text("one")
        first = read_current(self.root)
        (other / "new").write_text("two")
        self.assertEqual(len({v["dirty"] for v in (before, first, read_current(self.root))}), 3)

    def test_committed_changes_have_a_new_head_and_no_dirty_change(self):
        initial = read_current(self.root)
        self.item.write_text("modified")
        self.git("add", "--", "item")
        self.git("commit", "-qm", "second")
        current = read_current(self.root)
        self.assertNotEqual(initial["head"], current["head"])
        self.assertEqual(initial["dirty"], current["dirty"])

    def test_ignored_files_and_file_modes(self):
        (self.root / ".gitignore").write_text("local.*\n")
        before = read_current(self.root)
        (self.root / "local.one").write_text("unfinished")
        first = read_current(self.root)
        self.item.chmod(0o755)
        self.assertEqual(len({v["dirty"] for v in (before, first, read_current(self.root))}), 3)

    def test_missing_or_invalid_current(self):
        duplicate = b'{"allowed":2,' + json.dumps(self.record).encode()[1:]
        for value in (b"\xff", b"{", b"[]", duplicate,
                      json.dumps(dict(self.record, head="c" * 40)).encode(),
                      json.dumps(dict(self.record, dirty="a" * 64)).encode(),
                      json.dumps(dict(self.record, allowed=True)).encode(),
                      json.dumps(dict(self.record, pending=["same", "same"])).encode(),
                      json.dumps(dict(self.record, used=2)).encode(),
                      json.dumps(dict(self.record, private="private-value")).encode(),
                      json.dumps(dict(self.record, task_ref="../secret")).encode()):
            self.file.write_bytes(value)
            with self.subTest(value=value), self.assertRaises(Hold) as error:
                read_current(self.root)
            self.assertNotIn("private-value", str(error.exception))
        self.file.rename(self.area / "old.json")
        with self.assertRaises(Hold):
            read_current(self.root)

    def test_hardlink_current(self):
        os.link(self.file, self.area / "other")
        with self.assertRaises(Hold):
            read_current(self.root)

    def test_symlink_current(self):
        original = self.area / "preserved"
        self.file.rename(original)
        self.file.symlink_to(original)
        with self.assertRaises(Hold):
            read_current(self.root)

    def test_unsafe_private_directory(self):
        self.area.chmod(0o755)
        with self.assertRaises(Hold):
            read_current(self.root)

    def test_symlink_directory(self):
        private = self.root / "preserved"
        self.area.rename(private)
        self.area.symlink_to(private, target_is_directory=True)
        with self.assertRaises(Hold):
            read_current(self.root)

    def test_symlink_working_file(self):
        (self.root / "alias").symlink_to(self.item)
        with self.assertRaises(Hold):
            read_current(self.root)

    def test_special_working_file(self):
        os.mkfifo(self.root / "not-regular")
        with self.assertRaises(Hold):
            read_current(self.root)

    def test_nested_projects(self):
        nested = self.root / "nested"
        nested.mkdir()
        marker = nested / ".git"
        marker.mkdir()
        for name in (".git", ".thinkrelay"):
            with self.subTest(name=name), self.assertRaises(Hold) as error:
                read_current(self.root)
            self.assertEqual(error.exception.args[0], "nested_project")
            if name == ".git":
                marker.rename(nested / ".thinkrelay")

    def test_lock_indicates_changing_source(self):
        (self.root / ".git/index.lock").touch()
        with self.assertRaises(Hold) as error:
            read_current(self.root)
        self.assertEqual(error.exception.args[0], "source_changed")

    def test_growing_file_read_is_bounded_and_retryable(self):
        original = os.read
        sizes = []
        stat = self.item.stat()

        def update(fd, amount):
            if os.path.samestat(stat, os.fstat(fd)):
                sizes.append(amount)
                if len(sizes) <= 2:
                    with self.item.open("ab") as out:
                        out.write(b"more")
            return original(fd, amount)

        with patch("os.read", side_effect=update), self.assertRaises(Hold) as error:
            read_current(self.root)
        self.assertEqual(sizes, [stat.st_size])
        self.assertEqual(error.exception.args[0], "source_changed")

    def test_no_writes_or_inherited_git_configuration(self):
        def snapshot():
            return {entry.relative_to(self.root): (entry.stat().st_ctime_ns, entry.read_bytes())
                    for entry in self.root.rglob("*") if entry.is_file()}

        (self.root / ".gitattributes").write_text("item filter=demo\n")
        before = snapshot()
        trace = self.area / "trace"
        env = dict(GIT_DIR=str(self.root / "other"), GIT_TRACE=str(trace),
                   GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="core.fsmonitor",
                   GIT_CONFIG_VALUE_0="unexpected", GIT_CONFIG_KEY_1="filter.demo.clean",
                   GIT_CONFIG_VALUE_1="unexpected")
        with patch.dict(os.environ, env), patch("subprocess.run", wraps=subprocess.run) as calls:
            read_current(self.root)
        for call in calls.call_args_list:
            command, actual = call.args[0], call.kwargs["env"]
            self.assertNotIn("status", command)
            self.assertNotIn("diff", command)
            self.assertIn("core.fsmonitor=false", command)
            self.assertIn("core.hooksPath=/dev/null", command)
            self.assertEqual(actual["GIT_ALLOW_PROTOCOL"], "")
            self.assertEqual(actual["GIT_OPTIONAL_LOCKS"], "0")
            self.assertEqual(actual["GIT_CONFIG_GLOBAL"], os.devnull)
            self.assertFalse(actual.keys() & env.keys())
        self.assertEqual(snapshot(), before)

    def test_missing_tracked_file_and_unusual_filename(self):
        before = read_current(self.root)
        moved = self.area / "moved"
        self.item.rename(moved)
        missing = read_current(self.root)
        moved.rename(self.root / "tab\tline\n")
        renamed = read_current(self.root)
        self.assertEqual(len({v["dirty"] for v in (before, missing, renamed)}), 3)

    def test_replaced_current_during_read_is_retryable(self):
        original = os.read
        old = self.file.stat()

        def replace(fd, amount):
            result = original(fd, amount)
            if os.path.samestat(old, os.fstat(fd)):
                self.file.rename(self.area / "old")
                self.file.write_text(json.dumps(self.record))
            return result

        with patch("os.read", side_effect=replace), self.assertRaises(Hold) as error:
            read_current(self.root)
        self.assertEqual(error.exception.args[0], "source_changed")

    def test_truncated_working_file_is_retryable(self):
        original = os.read
        stat = self.item.stat()

        def read(fd, amount):
            if os.path.samestat(stat, os.fstat(fd)):
                return b""
            return original(fd, amount)

        with patch("os.read", side_effect=read), self.assertRaises(Hold) as error:
            read_current(self.root)
        self.assertEqual(error.exception.args[0], "source_changed")

    def test_staged_private_area_or_committed_private_area(self):
        (self.area / "example").write_text("synthetic marker")
        self.git("add", "--", ".thinkrelay/example")
        with self.assertRaises(Hold) as error:
            read_current(self.root)
        self.assertEqual(error.exception.args[0], "tracked_private")
        self.git("commit", "-qm", "synthetic private marker")
        with self.assertRaises(Hold) as error:
            read_current(self.root)
        self.assertEqual(error.exception.args[0], "tracked_private")

    def test_replaced_current_during_git_is_retryable(self):
        from thinkrelay.compact import _git_state

        def replace(root, directory):
            self.file.rename(self.area / "old")
            self.file.write_text(json.dumps(self.record))
            return _git_state(root, directory)

        with patch("thinkrelay.compact._git_state", side_effect=replace), self.assertRaises(Hold) as error:
            read_current(self.root)
        self.assertEqual(error.exception.args[0], "source_changed")

    def test_concurrent_audit_does_not_invalidate_current(self):
        from thinkrelay.compact import _git_state

        def audit(root, directory):
            (self.area / "audit").write_text("new audit")
            return _git_state(root, directory)

        before = read_current(self.root)
        with patch("thinkrelay.compact._git_state", side_effect=audit):
            self.assertEqual(before, read_current(self.root))
