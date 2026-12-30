"""Use only disposable Git roots, an empty HOME and local synthetic submissions."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from thinkrelay.candidate import inspect_candidate, integrate, validate_paths
from thinkrelay.project import setup
from thinkrelay.validation import Hold


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.folder / "source project"
        self.root.mkdir(mode=0o700)
        self.home = self.folder / "home"
        self.home.mkdir(mode=0o700)
        self.git("init", "-q", "-b", "main", "--template=")
        (self.root / "untouched").write_bytes(b"private base\n")
        self.git("add", "untouched")
        self.git("commit", "-qm", "history")
        self.old = self.git("rev-parse", "HEAD").decode().strip()
        (self.root / "sample.py").write_text("ORIGINAL = True\n")
        (self.root / "linked").symlink_to("untouched")
        (self.root / "tools").mkdir()
        exe = self.root / "tools/executable"
        exe.write_text("never run")
        exe.chmod(0o700)
        self.git("add", "sample.py", "linked", "tools")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD").decode().strip()
        setup(self.root, project_id="sample")
        self.parent = self.root / ".thinkrelay/artifacts/job"
        self.parent.mkdir(mode=0o700)
        self.area = self.parent / "revision"
        self.files = {"sample.py": "print('あ')\n", "src/deep/new.txt": "new\n"}

    def git(self, *args, cwd=None):
        env = dict(PATH="/usr/bin:/bin", HOME=str(self.home), GIT_CONFIG_GLOBAL="/dev/null",
                   GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="")
        return subprocess.check_output(
            ["/usr/bin/git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "core.hooksPath=/dev/null", *args], cwd=cwd or self.root, env=env, umask=0o077,
        )

    def build(self, mode="files", **options):
        values = dict(files=self.files, base=self.base, mode=mode)
        return integrate(self.root, self.area, **(values | options))

    def verify(self, target, **options):
        values = dict(files=self.files, base=self.base)
        inspect_candidate(self.area, target=target, **(values | options))

    def test_file_and_linked_worktree_preserve_owner_files_and_index(self):
        (self.root / "untouched").write_bytes(b"staged\n")
        self.git("add", "untouched")
        (self.root / "sample.py").write_bytes(b"unstaged\n")
        (self.root / "extra").write_bytes(b"untracked\n")
        index = (self.root / ".git/index").read_bytes()
        source = self.git("show-ref")
        for mode in ("files", "worktree"):
            with self.subTest(mode=mode):
                self.area = self.parent / mode
                target = self.build(mode)
                self.verify(target)
                repo = self.area / "repo.git"
                work = self.area / "submitted"
                self.assertEqual(target, self.git("rev-parse", "candidate", cwd=repo).decode().strip())
                self.assertEqual(self.git("rev-parse", target + "^", cwd=repo).decode().strip(), self.base)
                self.assertEqual(self.git("cat-file", "blob", target + ":untouched", cwd=repo), b"private base\n")
                for name, data in self.files.items():
                    self.assertEqual((work / name).read_bytes(), data.encode())
                    self.assertEqual(self.git("cat-file", "blob", target + ":" + name, cwd=repo), data.encode())
                self.assertFalse((work / "untouched").exists())
                self.assertFalse((work / "linked").is_symlink())
                self.assertFalse((work / "extra").exists())
                self.assertEqual((work / ".git").is_file(), mode == "worktree")
                if mode == "worktree":
                    self.assertEqual(self.git("rev-parse", "HEAD", cwd=work).decode().strip(), self.base)
                    self.assertIn(b"locked", self.git("worktree", "list", "--porcelain", cwd=repo))
                self.assertEqual(self.git("show-ref"), source)
                self.assertEqual((self.root / ".git/index").read_bytes(), index)
                self.assertEqual((self.root / "sample.py").read_bytes(), b"unstaged\n")
                self.assertEqual((self.root / "untouched").read_bytes(), b"staged\n")
                self.assertEqual((self.root / "extra").read_bytes(), b"untracked\n")
                self.assertEqual(self.git("worktree", "list", "--porcelain").count(b"worktree "), 1)

    def test_unsafe_paths_and_collisions(self):
        for paths in ([], ["a"] * 2, ["a", "a/b"], ["a/b", "a"], ["A/x", "a/y"],
                      ["../x"], ["a//b"], [""], ["/tmp/x"], ["a/./x"], ["a\\b"],
                      ["t\nx"], ["-o"], ["a\x00"], ["a."], [None], ["x" * 128],
                      ["x/.git/y"], [".thinkrelay/stop"], ["AGENTS.md"], ["x/Claude.md"],
                      ["settings.json"], ["hooks/sample"], ["thinkrelay.toml"], ["x/secret.json"],
                      ["x/private.key"], ["auth.json"], [".codex/config.toml"], [".claude/hook"],
                      ["credentials.json"], [str(i) for i in range(65)]):
            with self.subTest(paths=paths), self.assertRaises(Hold):
                validate_paths(paths)
        self.assertIsNone(validate_paths(["src/test_case.py", "tests/synthetic-2.txt"]))

    def test_invalid_text_or_revision_does_not_claim_area(self):
        for kwargs in (dict(base=self.old), dict(base="HEAD"), dict(mode="shell"),
                       dict(files=[]), dict(files={"x": b"x"}), dict(files={"x": "x\0"}),
                       dict(files={"x": "\ud800"}), dict(files={"x": "é" * 32769})):
            with self.subTest(kwargs=list(kwargs)), self.assertRaises(Hold):
                self.build(**kwargs)
            self.assertFalse(self.area.exists())

    def test_preserve_unchanged_input_but_require_a_real_change(self):
        with self.assertRaises(Hold):
            self.build(files={"sample.py": "ORIGINAL = True\n"})
        self.area = self.parent / "changed"
        self.files = {"sample.py": "ORIGINAL = True\n", "empty": "", "full": "é" * 32768}
        self.verify(self.build())

    def test_git_base_directory_symlink_executable_and_parent_are_protected(self):
        for i, name in enumerate(("linked", "linked/foo", "sample.py/x", "tools",
                                  "tools/executable", "Sample.py", "Tools/other")):
            self.area = self.parent / str(i)
            with self.subTest(name=name), self.assertRaises(Hold):
                self.build(files={name: "change"})
            self.assertFalse((self.area / "submitted").exists())

    def test_no_overwrite_and_no_outside_or_symlink_parent(self):
        other = self.folder / "other"
        other.mkdir(mode=0o700)
        (self.parent / "linked").symlink_to(other)
        public = self.parent / "public"
        public.mkdir()
        public.chmod(0o755)
        for path in (other / "result", self.parent / "linked/result", public / "result",
                     self.parent / "../result", self.parent, self.root / ".thinkrelay/state/output"):
            self.area = path
            with self.subTest(path=path), self.assertRaises(Hold):
                self.build()
        self.assertFalse(list(other.iterdir()))

    def test_stop_and_duplicate_area(self):
        target = self.build()
        with self.assertRaises(Hold):
            self.build()
        self.verify(target)
        (self.root / ".thinkrelay/state/STOP").touch()
        self.area = self.parent / "again"
        with self.assertRaises(Hold):
            self.build()
        self.assertFalse(self.area.exists())

    def test_inspection_checks_fixed_revision_and_submitted_content(self):
        target = self.build("worktree")
        for kwargs in (dict(base=self.old), dict(files={"sample.py": "print('あ')\n"}),
                       dict(files=dict(self.files, **{"sample.py": "other"}))):
            with self.subTest(kwargs=list(kwargs)), self.assertRaises(Hold):
                self.verify(target, **kwargs)
        with self.assertRaises(Hold):
            self.verify("HEAD")
        (self.area / "submitted/sample.py").write_text("tampered")
        with self.assertRaises(Hold):
            self.verify(target)

    def test_reject_additional_outputs_and_replaced_git_ref(self):
        target = self.build()
        (self.area / "submitted/extra").write_text("stale")
        with self.assertRaises(Hold):
            self.verify(target)
        self.area = self.parent / "other"
        target = self.build()
        self.git("update-ref", "refs/heads/candidate", self.base, cwd=self.area / "repo.git")
        with self.assertRaises(Hold):
            self.verify(target)

    def test_no_filters_or_git_environment_override(self):
        marker = self.folder / "ran"
        (self.root / ".gitattributes").write_text("*.py filter=synthetic\n")
        self.git("config", "filter.synthetic.clean", f"touch '{marker}'")
        self.git("config", "filter.synthetic.smudge", f"touch '{marker}'")
        self.git("config", "core.fsmonitor", f"touch '{marker}'")
        with patch.dict(os.environ, GIT_DIR=str(self.folder / "never"),
                        GIT_INDEX_FILE=str(marker), GIT_TRACE=str(marker)):
            self.verify(self.build("worktree"))
        self.assertFalse(marker.exists())

    def test_workspace_tampering_does_not_change_accepted_revision(self):
        target = self.build("worktree")
        admin = self.area / "repo.git/worktrees/submitted"
        (admin / "HEAD").write_text(target + "\n")
        with self.assertRaises(Hold):
            self.verify(target)

    def test_inspection_rejects_unexpected_file_sharing(self):
        target = self.build()
        (self.folder / "alias").hardlink_to(self.area / "submitted/sample.py")
        with self.assertRaises(Hold):
            self.verify(target)

    def test_mid_build_interruption_preserves_workspace(self):
        with patch("thinkrelay.candidate._commit", side_effect=OSError("interrupted")):
            with self.assertRaises(Hold):
                self.build()
        self.assertTrue((self.area / "repo.git/HEAD").is_file())
        with self.assertRaises(Hold):
            self.build()
        self.assertFalse((self.area / "submitted").exists())
