"""Exercise the installed CLI against disposable Git roots. Never use the real HOME."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import thinkrelay
from thinkrelay.project import DIRECTORIES, setup
from thinkrelay.validation import Hold


def snapshot(folder):
    return {p.relative_to(folder): (p.lstat().st_mode, p.lstat().st_mtime_ns,
                                    p.read_bytes() if stat.S_ISREG(p.lstat().st_mode) else None)
            for p in folder.rglob("*")}


class ProjectSetup(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.base / "home"
        self.home.mkdir(mode=0o700)
        self.env = dict(PATH="/usr/bin:/bin", HOME=str(self.home), LANG="C.UTF-8",
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
                        PYTHONPATH=str(Path(thinkrelay.__file__).resolve().parents[1]))
        self.root = self.repo("project with spaces")
        self.config = self.root / "thinkrelay.toml"
        self.area = self.root / ".thinkrelay"

    def git(self, directory, *args):
        return subprocess.check_output(["git", *args], cwd=directory, env=self.env, umask=0o077)

    def repo(self, name):
        folder = self.base / name
        folder.mkdir(mode=0o700)
        self.git(folder, "init", "--template=", "-q")
        return folder

    def cli(self, *args, cwd=None, code=0, env=None):
        result = subprocess.run([sys.executable, "-BPS", "-m", "thinkrelay", *args],
                                cwd=cwd or self.root, input=b"", capture_output=True,
                                env=env or self.env, timeout=20, umask=0o077)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        self.assertEqual(result.stderr, b"")
        for sensitive in (b"do-not-print", os.fsencode(self.base)):
            self.assertNotIn(sensitive, result.stdout)
        return json.loads(result.stdout)

    def test_plan_setup_repeat_and_diagnosis(self):
        for f in ("AGENTS.md", "CLAUDE.md", ".gitignore"):
            (self.root / f).write_bytes(b"do-not-print\n")
        before = snapshot(self.base)
        plan = self.cli("setup", "--plan", "--project-id", "alpha")
        self.assertEqual(plan["changes"], ["thinkrelay.toml", ".thinkrelay"])
        self.assertEqual(snapshot(self.base), before)
        first = self.cli("setup", "--project-id", "alpha")
        self.assertEqual(first["status"], "created")
        self.assertFalse(first["launch_authorized"])
        self.assertEqual({p.name for p in self.area.iterdir() if p.is_dir()}, set(DIRECTORIES))
        for p in (self.area, *self.area.iterdir()):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o700 if p.is_dir() else 0o600)
        self.assertEqual(self.git(self.root, "ls-files", "--others", "--exclude-standard",
                                  "--", ".thinkrelay"), b"")
        after = snapshot(self.base)
        for p, entry in before.items():
            if (self.base / p).is_file():
                self.assertEqual(after[p], entry)
        self.assertEqual(self.cli("setup")["changes"], [])
        self.assertEqual(self.cli("setup", "--project-id", "alpha")["status"], "ready")
        self.cli("setup", "--project-id", "beta", code=2)
        result = self.cli("doctor", "--project")
        self.assertEqual(result["status"], "clear")
        self.assertFalse(result["launch_authorized"])
        self.assertEqual(result["isolation_probe"], "not_checked")
        self.assertEqual(snapshot(self.base), after)

    def test_setup_hub_prompt_is_personal_and_does_not_enroll(self):
        env = dict(self.env, THINKRELAY_LANG="en", LANG="ja_JP.UTF-8")
        before = snapshot(self.base)
        self.cli("setup", "--project-id", "alpha", "--lang", "fr", code=2)
        self.cli("setup", "--project-id", "alpha", "--lang", "ja", "--lang", "ja", code=2)
        self.assertNotIn("hub_prompt", self.cli("setup", "--project-id", "alpha", "--plan"))
        self.assertEqual(snapshot(self.base), before)
        report = self.cli("setup", "--project-id", "alpha", "--conversation-lang", "ja", env=env)
        self.assertEqual(report["hub_prompt"]["language"], "en")
        self.assertFalse(report["hub_prompt"]["launch_authorized"])
        self.assertTrue(report["hub_prompt"]["requires_prepared_folder"])
        after = snapshot(self.base)
        second = self.cli("setup", "--lang", "ja", env=env)
        self.assertEqual(second["hub_prompt"]["text"], "Hubとして受信を開始してください")
        self.assertEqual(snapshot(self.base), after)
        self.assertEqual(list((self.area / "sessions").iterdir()), [])
        self.assertFalse((self.root / "CLAUDE.md").exists())

    def test_native_preflight_is_explicit_and_never_grants_launch(self):
        self.cli("setup")
        options = ("doctor", "--project", "--include-home")
        self.assertNotIn("native", self.cli(*options))
        for args in [(), ("--project",), ("--include-home",)]:
            self.cli("doctor", *args, "--check-native", code=2)
        self.cli(*options, "--check-native", "--check-native", code=2)
        report = self.cli(*options, "--check-native", code=2)
        self.assertIn("native_unverified", report["reasons"])
        self.assertEqual(report["native"]["runtime"], "not_checked")
        self.assertNotIn("details", report["native"])
        self.assertFalse(report["launch_authorized"] or report["native"]["launch_authorized"])

    def test_native_inventory_distinguishes_setup_sources_without_disclosing_contents(self):
        self.cli("setup")
        (self.home / ".codex").mkdir(mode=0o700)
        (self.home / ".codex/AGENTS.md").write_text("do-not-print")
        (self.home / ".codex/config.toml").write_text(
            'model_reasoning_effort="medium"\nnotify=[]\ndo-not-print=1\n'
            '[mcp_servers.example]\ncommand="do-not-print"')
        (self.home / ".claude.json").write_text("do-not-print")
        (self.root / ".mcp.json").write_text("do-not-print")
        (self.root / ".claude").mkdir(mode=0o700)
        (self.root / ".claude/skills").mkdir()
        (self.root / ".codex").mkdir(mode=0o700)
        (self.root / ".codex/hooks.json").write_text('{"hooks":{}}')
        (self.root / ".codex/hooks.json").chmod(0o600)
        config = self.home / ".codex/config.toml"
        config.chmod(0o660)
        unsafe = self.cli("doctor", "--project", "--include-home", "--check-native", code=2)
        self.assertIn("hook_config_unverified", unsafe["reasons"])
        self.assertNotIn("mcp", unsafe["native"]["adapters"]["codex"])
        config.chmod(0o600)
        before = snapshot(self.base)
        report = self.cli("doctor", "--project", "--include-home", "--check-native", "--details", code=2)
        items = {(row["scope"], row["tool"], row["kind"]) for row in report["native"]["details"]}
        self.assertTrue({("home", "codex", "instructions"), ("home", "codex", "configuration"),
                         ("home", "codex", "model_settings"), ("home", "codex", "notify"),
                         ("home", "codex", "mcp"),
                         ("home", "claude-code", "configuration"), ("project", "claude-code", "mcp"),
                         ("project", "claude-code", "extensions"), ("project", "codex", "hooks")} <= items)
        self.assertEqual(snapshot(self.base), before)

    def test_native_unsafe_inputs_and_custom_home_never_follow_links(self):
        self.cli("setup")
        (self.root / ".codex").symlink_to(self.home)
        (self.home / "AGENTS.md").symlink_to(self.base / "missing")
        env = dict(self.env, CODEX_HOME=str(self.base / "do-not-print"))
        result = self.cli("doctor", "--project", "--include-home", "--check-native", env=env, code=2)
        kinds = result["native"]["adapters"]["codex"]
        self.assertIn("unsafe_path", kinds)
        self.assertIn("custom_config_home", kinds)

    def test_shared_config_only_and_peer_checks(self):
        first = self.cli("setup")
        other = self.repo("second")
        shutil.copyfile(self.config, other / self.config.name)
        other_config = other / self.config.name
        other_config.chmod(0o600)
        other_config.write_bytes(other_config.read_bytes() + b"\n# preserved\n")
        original = other_config.read_bytes()
        result = self.cli("setup", cwd=other)
        self.assertEqual(result["project_id"], first["project_id"])
        self.assertEqual(other_config.read_bytes(), original)
        third = self.repo("third")
        self.cli("setup", "--project-id", "third", cwd=third)
        baseline = snapshot(self.base)
        self.assertEqual(self.cli("doctor", "--project", "--peer", str(third))["peers"], 1)
        for peer, reason in [(other, "duplicate_project_id"), (self.root, "path_overlap"),
                             (self.base, "path_overlap"), (self.home, "peer_unverified")]:
            report = self.cli("doctor", "--project", "--peer", str(peer), code=2)
            self.assertIn(reason, report["reasons"])
        self.assertEqual(snapshot(self.base), baseline)

    def test_foreign_state_and_moved_directory(self):
        self.cli("setup")
        other = self.repo("second")
        shutil.copy2(self.config, other / self.config.name)
        shutil.copytree(self.area, other / self.area.name)
        self.assertEqual(self.cli("setup", cwd=other, code=2)["reason"], "project_binding_mismatch")
        inbox = self.area / "inbox"
        inbox.rename(self.area / "preserved")
        inbox.mkdir(mode=0o700)
        self.assertEqual(self.cli("doctor", "--project", code=2)["reason"],
                         "project_binding_mismatch")

    def test_move_even_on_same_filesystem_needs_explicit_migration(self):
        self.cli("setup")
        moved = self.root.rename(self.base / "relocated")
        before = snapshot(moved)
        self.assertEqual(self.cli("setup", cwd=moved, code=2)["reason"], "project_binding_mismatch")
        self.assertEqual(snapshot(moved), before)

    def test_unmanaged_and_interrupted_setup_are_not_adopted(self):
        self.area.mkdir(mode=0o700)
        (self.area / "state").write_bytes(b"do-not-print")
        before = snapshot(self.base)
        self.cli("setup", code=2)
        self.assertEqual(snapshot(self.base), before)
        other = self.repo("interrupted")
        with patch("thinkrelay.project._binding", side_effect=OSError):
            with self.assertRaises(Hold):
                setup(other)
        before = snapshot(other)
        self.cli("setup", cwd=other, code=2)
        self.cli("doctor", "--project", cwd=other, code=2)
        self.assertEqual(snapshot(other), before)

    def test_reject_invalid_repo_or_config(self):
        child = self.root / "child"
        child.mkdir(mode=0o700)
        for root in (self.home, child):
            self.cli("setup", cwd=root, code=2)
            self.assertEqual(list(root.iterdir()), [])
        self.cli("setup", "--project-id", "../do-not-print", code=2)
        self.cli("setup", "--plan", "--plan", code=2)
        self.assertFalse(self.config.exists())
        self.config.write_bytes(b"not valid toml do-not-print")
        self.config.chmod(0o600)
        self.cli("setup", code=2)
        self.assertFalse(self.area.exists())

    def test_git_env_and_hooks_ignored(self):
        other = self.repo("other")
        hook = self.home / "fsmonitor"
        hook.write_text("#!/bin/sh\ntouch " + str(self.home / "unexpected") + "\n")
        hook.chmod(0o700)
        self.git(self.root, "config", "core.fsmonitor", str(hook))
        before = snapshot(other)
        self.cli("setup", env=dict(self.env, GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(other)))
        self.assertTrue(self.config.is_file())
        self.assertEqual(snapshot(other), before)
        self.assertFalse((self.home / "unexpected").exists())

    def test_reject_linked_config_and_git_metadata(self):
        anchor = self.home / "unrelated"
        anchor.write_bytes(b"do-not-print")
        for name in ("config", "state", "hardlink", "fifo", "git"):
            repo = self.repo(name)
            if name == "git":
                (repo / ".git").rename(repo / "backup")
                (repo / ".git").symlink_to(self.root / ".git")
            elif name == "hardlink":
                os.link(anchor, repo / "thinkrelay.toml")
            elif name == "fifo":
                os.mkfifo(repo / "thinkrelay.toml")
            else:
                (repo / ("thinkrelay.toml" if name == "config" else ".thinkrelay")).symlink_to(anchor)
            before = snapshot(self.base)
            self.cli("setup", cwd=repo, code=2)
            self.assertEqual(snapshot(self.base), before)

    def test_tracked_state_and_private_permissions(self):
        self.cli("setup")
        (self.area / "state").chmod(0o750)
        self.cli("doctor", "--project", code=2)
        (self.area / "state").chmod(0o700)
        (self.area / "state" / "STOP").mkdir(mode=0o700)
        result = self.cli("doctor", "--project", code=2)
        self.assertIn("project_stopped", result["reasons"])
        self.git(self.root, "add", "--force", ".thinkrelay/binding.json")
        self.assertEqual(self.cli("setup", code=2)["reason"], "tracked_private_state")

    def test_home_is_opt_in_and_no_hook_is_run(self):
        self.cli("setup")
        folder = self.home / ".claude"
        folder.mkdir(mode=0o700)
        settings = folder / "settings.json"
        settings.write_text('{"hooks":{"SessionStart":[{"command":"do-not-print"}]}}')
        settings.chmod(0o600)
        before = snapshot(self.base)
        self.assertEqual(self.cli("doctor", "--project")["status"], "clear")
        self.cli("doctor", "--include-home", code=2)
        result = self.cli("doctor", "--project", "--include-home", code=2)
        self.assertEqual(result["reasons"], ["global_hooks"])
        custom = self.cli("doctor", "--project", "--include-home", code=2,
                          env=dict(self.env, CODEX_HOME="/other/do-not-print"))
        self.assertIn("custom_config_home", custom["reasons"])
        self.assertEqual(snapshot(self.base), before)

    def test_default_json_and_details_are_separate(self):
        self.cli("setup")
        (self.home / ".claude").mkdir(mode=0o700)
        settings = self.home / ".claude/settings.json"
        settings.write_text('{"hooks":{},"unrelated":"do-not-print"}')
        settings.chmod(0o600)
        codex = self.home / ".codex"
        codex.mkdir(mode=0o700)
        codex.chmod(0o775)
        (codex / "hooks.json").write_text('{"hooks":{"command":"do-not-print"}}')
        before = snapshot(self.base)
        args = ("doctor", "--project", "--include-home")
        basic = self.cli(*args, code=2)
        self.assertEqual(basic, dict(
            schema_version=1, status="hold", reasons=["global_hooks", "hook_config_unverified"],
            scope="project_and_home", peers=0, cli_on_path=basic["cli_on_path"],
            isolation_probe="not_checked", launch_authorized=False))
        detailed = self.cli(*args, "--details", code=2)
        self.assertEqual(detailed, dict(basic, details=[
            dict(scope="home", tool="claude-code", kind="declaration"),
            dict(scope="home", tool="codex", kind="directory_permissions"),
        ]))
        project = self.cli("doctor", "--project")
        self.assertEqual(self.cli("doctor", "--project", "--details"), dict(project, details=[]))
        self.assertEqual(self.cli("doctor", "--details", code=2)["reason"], "project_required")
        self.assertEqual(self.cli(*args, "--details", "--details", code=2)["reason"],
                         "duplicate_argument")
        self.assertEqual(snapshot(self.base), before)

    def test_managed_project_does_not_mask_home_issues_then_recheck(self):
        from thinkrelay import project_hooks
        setup(self.root, project_id="alpha")
        binding = dict(project_id="alpha", repo_id="repo", worktree_id="main",
                       session_id="example", product="codex")
        config = dict(schema_version=1, root=str(self.root), ttl_seconds=300, sequence=1,
                      binding=binding, boundary_id="boundary-1", trigger="auto", turn_id="turn-1")
        boundary = self.area / "boundary.json"
        boundary.write_text(json.dumps(config))
        boundary.chmod(0o600)
        options = dict(product="codex", config=".thinkrelay/boundary.json")
        approved = project_hooks.plan(self.root, **options)
        project_hooks.apply(self.root, **options, approval=approved["approval"])
        baseline = snapshot(self.root)
        (self.home / ".claude").mkdir(mode=0o700)
        settings = self.home / ".claude/settings.json"
        settings.write_text('{"hooks":{}}')
        settings.chmod(0o600)
        folder = self.home / ".codex"
        folder.mkdir(mode=0o700)
        folder.chmod(0o775)
        args = ("doctor", "--project", "--include-home", "--details")
        report = self.cli(*args, code=2)
        self.assertEqual(report["reasons"], ["global_hooks", "hook_config_unverified"])
        self.assertEqual(report["details"], [
            dict(scope="home", tool="claude-code", kind="declaration"),
            dict(scope="home", tool="codex", kind="directory_permissions")])
        self.assertFalse(report["launch_authorized"])
        folder.chmod(0o700)
        self.assertEqual(self.cli(*args, code=2)["reasons"], ["global_hooks"])
        settings.write_text("{}")
        checked = self.cli(*args)
        self.assertEqual(checked["status"], "clear")
        self.assertFalse(checked["launch_authorized"])
        self.assertEqual(checked["details"], [])
        self.assertEqual(snapshot(self.root), baseline)

    def test_explicit_home_and_project_problems_have_distinct_scopes(self):
        self.cli("setup")
        (self.root / ".claude").mkdir(mode=0o700)
        settings = self.root / ".claude/settings.json"
        settings.write_text('{"hooks": "do-not-print"}')
        settings.chmod(0o600)
        (self.home / ".claude").mkdir(mode=0o700)
        local = self.home / ".claude/settings.local.json"
        local.write_text('{"hooks":{}} do-not-print')
        local.chmod(0o600)
        args = ("doctor", "--project", "--details", "--include-home")
        custom = self.cli(*args, code=2, env=dict(self.env, CODEX_HOME="/other/do-not-print"))
        self.assertEqual(custom["details"], [
            dict(scope="home", tool="claude-code", kind="parse_error"),
            dict(scope="home", tool="codex", kind="custom_config_home"),
            dict(scope="project", tool="claude-code", kind="declaration")])
        self.assertEqual(custom["reasons"],
                         ["custom_config_home", "hook_config_unverified", "project_hooks"])
        invalid = self.cli(*args, code=2, env=dict(self.env, HOME="do-not-print"))
        self.assertEqual(invalid["details"], [
            dict(scope="home", tool="common", kind="unsafe_path"),
            dict(scope="project", tool="claude-code", kind="declaration")])

    def test_project_hook_blocks_without_running_commands(self):
        self.cli("setup")
        folder = self.root / ".codex"
        folder.mkdir(mode=0o700)
        settings = folder / "hooks.json"
        settings.write_text('{"hooks":{"SessionStart":[{"command":"touch unexpected"}]}}')
        settings.chmod(0o600)
        before = snapshot(self.base)
        self.assertEqual(self.cli("doctor", "--project", code=2)["reasons"], ["project_hooks"])
        self.assertEqual(snapshot(self.base), before)

    def test_isolation_probe_fails_closed(self):
        from thinkrelay.project_doctor import diagnose_project
        setup(self.root, project_id="alpha")
        with patch("thinkrelay.project_doctor._probe_isolation", return_value=False) as probe:
            self.assertFalse(diagnose_project(self.root)["launch_authorized"])
            probe.assert_not_called()
            report = diagnose_project(self.root, probe_isolation=True)
            self.assertEqual(report["status"], "hold")
            self.assertIn("isolation_unverified", report["reasons"])

    def test_competing_initializers(self):
        def initialize(project_id):
            try:
                return setup(self.root, project_id=project_id)["status"]
            except Hold:
                return "hold"
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = list(pool.map(initialize, ["alpha", "beta"]))
        self.assertCountEqual(attempts, ["created", "hold"])
        self.assertEqual(self.cli("setup")["status"], "ready")
