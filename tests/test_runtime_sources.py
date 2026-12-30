"""All paths are disposable. No real client, namespace, sign-in or token exchange."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

from thinkrelay import adapter, hub, isolation, login_probe, project_doctor, runtime_sources
from thinkrelay.isolation import exchange as guarded_exchange
from thinkrelay.validation import Hold
from test_conditional_plan import PreparedRuntime
from test_project_setup import snapshot


class Sources(PreparedRuntime):
    def setUp(self):
        super().setUp()
        self.os_home = SimpleNamespace(pw_dir=str(self.home.parent / "ordinary"))
        self.enterContext(patch.object(runtime_sources.pwd, "getpwuid", return_value=self.os_home))
        self.enterContext(patch.object(project_doctor, "_probe_isolation", return_value=True))
        self.original_probe = login_probe.probe
        self.probe = self.enterContext(patch.object(login_probe, "probe", return_value=True))
        self.doctor = ("doctor", "--project", "--include-home", "--check-layout", "--details")
        self.hooks = self.home / ".claude/settings.json"
        self.login = self.home / ".codex/auth.json"

    def split_cli(self):
        directory = self.home.parent / "private-fixture-cli"
        directory.mkdir(mode=0o750)
        (self.home / ".local").rename(directory / ".local")
        for name, _, _, version in isolation._CLI.values():
            entry = directory / ".local/bin" / name
            entry.rename(entry.with_suffix(".previous"))
            entry.symlink_to(directory / ".local/share" / version)
        self.enterContext(patch.dict(os.environ, THINKRELAY_CLI_HOME=str(directory)))
        return directory

    def test_separate_cli_and_login_bound_to_plan_and_child(self):
        old = hub.plan(self.root, self.pair)
        directory = self.split_cli()
        before = snapshot(self.home), snapshot(directory)
        result = self.command(*self.doctor, code=0)
        self.assertEqual(result["runtime"]["cli_source"], "separate")
        self.assertEqual(result["runtime"]["login_source"], "dedicated")
        current = self.command("hub", "plan", data=self.pair, code=0)
        self.assertNotEqual(old["approval"], current["approval"])
        with self.assertRaisesRegex(Hold, "approval_mismatch"):
            hub.run(self.root, self.pair, old["approval"], resume=True)
        for role in current["profiles"].values():
            self.assertEqual(role["login_concurrency"], "exclusive_per_profile")
            name = role["adapter"]
            _, login, _, version = isolation._CLI[name]
            cmd = isolation._command(name, role["runtime"])
            self.assertIn(str(directory / ".local/share" / version), cmd)
            self.assertIn(str(self.home / login), cmd)
            self.assertNotIn(str(self.metadata), cmd)
            self.assertNotIn(str(self.root), cmd)
            self.assertNotIn(str(self.home), cmd)
            self.assertNotIn("THINKRELAY_CLI_HOME", cmd)
            self.assertNotIn(str(directory / login), cmd)
            self.assertIn("--clearenv", cmd)
        self.assertEqual(before, (snapshot(self.home), snapshot(directory)))
        self.assert_no_execution()

    def test_existing_login_detected_without_opening_credentials_or_metadata(self):
        del os.environ["THINKRELAY_LOGIN_SOURCE"]
        self.os_home.pw_dir = str(self.home)
        self.home.chmod(0o750)
        self.hooks.write_text('{"hooks":{"test":"private-fixture"}}')
        before = snapshot(self.home)
        original = os.open

        def opened(name, *args, **kwargs):
            self.assertNotIn(Path(name).name, (".credentials.json", "auth.json", ".claude.json"))
            return original(name, *args, **kwargs)

        with patch("os.open", opened), patch.object(isolation, "_claude_account", side_effect=AssertionError):
            result = self.command(*self.doctor, "--probe-isolation")
            self.assertEqual(result["layout"]["status"], "layout_only")
            self.assertEqual(result["reasons"], ["login_concurrency_unverified", "login_refresh_unverified"])
            self.assertFalse(result["launch_authorized"])
            self.assertNotIn("approval", result)
            runtime = result["runtime"]
            self.assertEqual(runtime["global_hooks"], "excluded_in_probe")
            self.assertEqual(runtime["login_source"], "existing")
            self.assertEqual(set(runtime["adapters"]), set(isolation._CLI))
            for info in runtime["adapters"].values():
                self.assertEqual(info["login"], "present")
                self.assertEqual(info["authentication"], "not_checked")
                self.assertEqual(info["billing"], "not_checked")
                self.assertEqual(sorted(info["blockers"]), result["reasons"])
            self.assertEqual(self.probe.call_count, 2)
            for command, request in (("hub", self.pair), ("adapter", self.job)):
                result = self.command(command, "plan", data=request)
                self.assertEqual(result["reason"], "login_refresh_unverified")
        self.assertEqual(before, snapshot(self.home))
        self.assert_no_execution()

    def test_normal_home_cannot_be_relabelled_as_private(self):
        self.os_home.pw_dir = str(self.home)
        for source in ("shared", "dedicated", "private-fixture", ""):
            with self.subTest(source=source), patch.dict(os.environ, THINKRELAY_LOGIN_SOURCE=source):
                self.assertIn("invalid_login_source", self.command(*self.doctor)["reasons"])
                with self.assertRaisesRegex(Hold, "invalid_login_source"):
                    isolation.fingerprint("codex")
        self.assert_no_execution()

    def test_omitting_the_choice_on_a_custom_home_does_not_assume_private_use(self):
        del os.environ["THINKRELAY_LOGIN_SOURCE"]
        self.assertEqual(self.command(*self.doctor)["runtime"]["login_source"], "existing")
        with self.assertRaisesRegex(Hold, "login_refresh_unverified"):
            adapter.plan(self.root, self.job)
        self.assert_no_execution()

    def test_simulated_support_is_version_and_provider_specific_and_reprobed(self):
        # Simulate a future validated build in memory. No external switch can do this.
        self.enterContext(patch.dict(os.environ, THINKRELAY_LOGIN_SOURCE="existing"))
        self.hooks.write_text('{"hooks":{}}')
        allowed = {("existing", "claude-code", isolation._CLI["claude-code"][3])}
        self.enterContext(patch.object(runtime_sources, "_VERIFIED_REUSE", allowed))
        result = self.command(*self.doctor, "--probe-isolation")
        self.assertEqual(result["runtime"]["adapters"]["claude-code"]["blockers"], [])
        self.assertIn("login_refresh_unverified", result["runtime"]["adapters"]["codex"]["blockers"])
        with self.assertRaisesRegex(Hold, "login_refresh_unverified"):
            hub.plan(self.root, self.pair)
        item = adapter.plan(self.root, self.job)
        self.assertFalse(item["launch_authorized"])
        self.assertEqual(item["login_source"], "existing")
        self.probe.return_value = False
        with self.assertRaisesRegex(Hold, "adapter_isolation_unverified"):
            adapter.run(self.root, self.job, item["approval"])
        self.probe.return_value = True
        with patch.dict(os.environ, THINKRELAY_LOGIN_SOURCE="shared"):
            with self.assertRaisesRegex(Hold, "login_refresh_unverified"):
                adapter.plan(self.root, self.job)
        self.assert_no_execution()

    def test_dedicated_home_declaration_cannot_be_cleared_by_a_probe(self):
        self.hooks.write_text('{"hooks":{}}')
        result = self.command(*self.doctor, "--probe-isolation")
        self.assertEqual(result["reasons"], ["global_hooks"])
        self.assertEqual(result["runtime"]["global_hooks"], "detected")
        self.assert_no_execution()

    def test_existing_shared_and_invalid_sources_never_reuse_approval(self):
        item = hub.plan(self.root, self.pair)
        single = adapter.plan(self.root, self.job)
        for mode in ("existing", "shared", "unknown"):
            with self.subTest(mode=mode), patch.dict(os.environ, THINKRELAY_LOGIN_SOURCE=mode):
                self.assertEqual(self.command("hub", "check", code=0)["runtime"], "not_checked")
                reason = "invalid_login_source" if mode == "unknown" else "login_refresh_unverified"
                for action in ("run", "resume"):
                    result = self.command("hub", action, "--approve", item["approval"], data=self.pair)
                    self.assertEqual(result["reason"], reason)
                with self.assertRaisesRegex(Hold, reason):
                    adapter.run(self.root, self.job, single["approval"])
                with self.assertRaisesRegex(Hold, reason):
                    isolation._command("claude-code", single["runtime"])
        self.assert_no_execution()

    def test_empty_namespace_alone_never_excludes_hooks(self):
        self.hooks.write_text('{"hooks":{}}')
        with patch.dict(os.environ, THINKRELAY_LOGIN_SOURCE="existing"):
            plain = self.command(*self.doctor)
            self.assertIn("global_hooks", plain["reasons"])
            self.probe.assert_not_called()
            self.probe.side_effect = lambda adapter: adapter != "codex"
            bad = self.command(*self.doctor, "--probe-isolation")
            self.assertIn("adapter_isolation_unverified", bad["reasons"])
            self.assertIn("global_hooks", bad["reasons"])
            self.assertEqual(bad["runtime"]["adapters"]["codex"]["isolation_probe"], "unverified")
            with patch.object(project_doctor, "_probe_isolation", return_value=False):
                self.probe.reset_mock()
                bad = self.command(*self.doctor, "--probe-isolation")
                self.assertIn("global_hooks", bad["reasons"])
                self.probe.assert_not_called()

    def test_project_custom_home_permissions_and_managed_settings_stay_blocking(self):
        self.hooks.write_text('{"hooks":{}}')
        self.enterContext(patch.dict(os.environ, THINKRELAY_LOGIN_SOURCE="existing"))
        with patch.object(runtime_sources, "managed", return_value="managed_settings"):
            self.assertIn("managed_settings", self.command(*self.doctor, "--probe-isolation")["reasons"])
        with patch.dict(os.environ, CODEX_HOME="private-fixture"):
            self.assertIn("custom_config_home", self.command(*self.doctor, "--probe-isolation")["reasons"])
        self.login.parent.chmod(0o770)
        (self.root / ".codex").mkdir()
        (self.root / ".codex/hooks.json").write_text('{"hooks":{}}')
        result = self.command(*self.doctor, "--probe-isolation")
        for reason in ("project_hooks", "global_hooks", "hook_config_unverified", "layout_unverified"):
            self.assertIn(reason, result["reasons"])
        self.assertEqual(result["runtime"]["adapters"]["codex"]["login"], "unverified")
        self.assertEqual(result["runtime"]["adapters"]["claude-code"]["login"], "present")

    def test_no_unsafe_cli_root_or_fallback(self):
        alias = self.home.parent / "alias"
        alias.symlink_to(self.home, target_is_directory=True)
        for path in ("", "/tmp/../tmp", "relative", "/", str(alias), str(self.root)):
            with self.subTest(path=path), patch.dict(os.environ, THINKRELAY_CLI_HOME=path):
                self.assertIn("layout_unverified", self.command(*self.doctor)["reasons"])
                with self.assertRaises(Hold):
                    adapter.plan(self.root, self.job)
        self.assert_no_execution()

    def test_home_gate_rechecked_at_plan_resume_and_before_handoff(self):
        plan = hub.plan(self.root, self.pair)
        self.hooks.write_text('{"hooks":{}}')
        for resume in (True, False):
            with self.assertRaisesRegex(Hold, "global_hooks"):
                hub.run(self.root, self.pair, plan["approval"], resume=resume)
        with self.assertRaisesRegex(Hold, "global_hooks"):
            adapter.plan(self.root, self.job)
        self.hooks.write_text('{}')
        item = adapter.plan(self.root, self.job)

        def change(item, prompt, check, authorize):
            self.hooks.write_text("{")
            authorize(self.fail)

        self.exchange.side_effect = change
        with self.assertRaisesRegex(Hold, "hook_config_unverified"):
            adapter.run(self.root, self.job, item["approval"])
        self.assertEqual(adapter.status(self.root, "one")["status"], "not_sent")

    def test_claude_login_replacement_invalidates_plan_and_worker_stays_read_only(self):
        self.opus_configuration()
        old = hub.plan(self.root, self.pair)
        login = self.home / ".claude/.credentials.json"
        fresh = login.with_name("new-fixture")
        fresh.write_bytes(b"updated-fixture")
        fresh.chmod(0o600)
        fresh.replace(login)
        with self.assertRaisesRegex(Hold, "approval_mismatch"):
            hub.run(self.root, self.pair, old["approval"])
        current = hub.plan(self.root, self.pair)
        self.assertFalse(current["launch_authorized"])
        for role in ("hub", "implementation", "test"):
            generation = current["profiles"][role]["runtime"]
            self.assertNotEqual(generation, old["profiles"][role]["runtime"])
            cmd = isolation._command("claude-code", generation)
            self.assertEqual(cmd.count(str(login)), 1)
            self.assertEqual(cmd[cmd.index(str(login)) - 1], "--ro-bind")
            self.assertNotIn(str(login.parent), cmd)
            self.assertNotIn(str(self.home), cmd)
        self.assert_no_execution()

    def test_refresh_between_plan_and_start_then_during_preflight(self):
        self.job.update(role="implementation", task_id="implementation")
        old = adapter.plan(self.root, self.job)
        self.login.write_text("synthetic-rotation")
        with self.assertRaisesRegex(Hold, "approval_mismatch"):
            adapter.run(self.root, self.job, old["approval"])
        self.exchange.assert_not_called()
        current = adapter.plan(self.root, self.job)

        def rotate(item, prompt, check, authorize):
            self.login.rename(self.home / "moved")
            self.login.write_text("synthetic-rotation")
            authorize(self.fail)

        self.exchange.side_effect = rotate
        with self.assertRaisesRegex(Hold, "plan_changed"):
            adapter.run(self.root, self.job, current["approval"])
        self.assertEqual(adapter.status(self.root, "one")["status"], "not_sent")

    def test_same_profile_exclusive_across_workers_other_provider_independent(self):
        def plan(adapter):
            return dict(adapter=adapter, runtime=isolation.fingerprint(adapter))

        def enter(item):
            with isolation._login_lease(item, lambda: None):
                return "entered"

        a, b = plan("codex"), plan("claude-code")
        before = snapshot(self.home)
        with ThreadPoolExecutor(1) as pool:
            with isolation._login_lease(a, lambda: None):
                self.assertEqual(pool.submit(enter, b).result(timeout=2), "entered")
                with patch.object(isolation.time, "monotonic", side_effect=[0, 186]):
                    with self.assertRaisesRegex(Hold, "login_busy"):
                        pool.submit(enter, a).result(timeout=2)
            self.assertEqual(enter(a), "entered")
        self.assertEqual(before, snapshot(self.home))

    def test_external_process_can_rotate_a_locked_profile_but_cannot_release_a_prompt(self):
        # An advisory directory lock binds cooperating clients only. Simulate an
        # independent login owner, using only the fixture's placeholder files.
        rotate = """
import fcntl, os, sys
from pathlib import Path
path = Path(sys.argv[1])
directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
try:
    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    pass
else:
    raise RuntimeError("login directory was not locked")
finally:
    os.close(directory)
assert path.read_bytes() == b"private-fixture"
with path.with_name("updated").open("xb") as replacement:
    replacement.write(b"replacement")
    os.fchmod(replacement.fileno(), 0o600)
os.replace(replacement.name, path)
"""
        self.exchange.side_effect = guarded_exchange

        def change(plan, prompt, check, authorize):
            path = self.home / isolation._CLI[plan["adapter"]][1]
            subprocess.run([sys.executable, "-IBS", "-c", rotate, path], check=True,
                           env={}, cwd=self.home, stdin=subprocess.DEVNULL, timeout=5)
            check()
            self.fail("continued with the previous login generation")

        for role in ("hub", "implementation"):
            with self.subTest(role=role), patch.object(isolation, "_exchange", change):
                job = dict(self.job, role=role, task_id=role, run_id="external-" + role)
                item = adapter.plan(self.root, job)
                with self.assertRaisesRegex(Hold, "login_changed"):
                    adapter.run(self.root, job, item["approval"])
                status = adapter.status(self.root, job["run_id"])
                self.assertEqual(status["status"], "not_sent")
                self.assertEqual(status["recovery"]["next_action"], "recheck_login_and_replan")
                self.assertFalse(status["retry"])
                with self.assertRaisesRegex(Hold, "approval_mismatch"):
                    adapter.run(self.root, job, item["approval"])
        self.assertEqual(self.exchange.call_count, 2)

    def test_observed_login_change_before_intent_does_not_send(self):
        self.exchange.side_effect = guarded_exchange
        item = adapter.plan(self.root, self.job)

        def change(plan, prompt, check, authorize):
            (self.home / ".claude/.credentials.json").write_bytes(b"changed")
            check()
            self.fail("preflight continued after an in-place update")

        with patch.object(isolation, "_exchange", change):
            error = self.command("adapter", "run", "--approve", item["approval"], data=self.job)
        self.assertEqual(error["reason"], "login_changed")
        self.assertEqual(error["recovery"]["next_action"], "check_adapter_status")
        report = self.command("adapter", "status", "--run-id", "one", code=0)
        self.assertEqual(report["status"], "not_sent")
        self.assertEqual(report["recovery"], dict(reason="login_changed", requires_replan=True,
                         requires_new_approval=True, next_action="recheck_login_and_replan",
                         retry=False, launch_authorized=False))
        stopped = adapter.status(self.root, "one", stop=True)
        self.assertEqual(stopped["recovery"]["next_action"], "reconcile_original")

    def test_login_change_with_conflicting_evidence_does_not_suggest_a_retry(self):
        self.exchange.side_effect = Hold("login_changed", "adapter.claude-code")
        item = adapter.plan(self.root, self.job)
        with self.assertRaisesRegex(Hold, "login_changed"):
            adapter.run(self.root, self.job, item["approval"])
        folder = self.root / ".thinkrelay/sessions/run-one"
        for data in (b"", b"after_intent\n", b"private-fixture"):
            (folder / "login_changed").write_bytes(data)
            error = self.command("adapter", "status", "--run-id", "one")
            self.assertEqual(error["reason"], "damaged_result")
            self.assertNotIn("recovery", error)
        (folder / "login_changed").write_bytes(b"before_intent\n")
        (folder / "intent").write_bytes(b"{}")
        with self.assertRaisesRegex(Hold, "damaged_result"):
            adapter.status(self.root, "one")

    def test_replaced_login_during_response_remains_unknown_without_retry(self):
        self.exchange.side_effect = guarded_exchange
        self.job.update(role="implementation", task_id="implementation")
        item = adapter.plan(self.root, self.job)

        def change(plan, prompt, check, authorize):
            authorize()
            replacement = self.login.with_name("next")
            replacement.write_bytes(self.login.read_bytes())
            replacement.chmod(0o600)
            os.replace(replacement, self.login)
            return {}

        with patch.object(isolation, "_exchange", change), self.assertRaisesRegex(Hold, "login_changed"):
            adapter.run(self.root, self.job, item["approval"])
        report = adapter.status(self.root, "one")
        self.assertEqual((report["status"], report["retry"]), ("unknown", False))
        self.assertEqual(report["recovery"]["next_action"], "reconcile_original")
        self.assertFalse(report["recovery"]["launch_authorized"])
        self.assertNotIn("output", adapter.status(self.root, "one", result=True))
        with self.assertRaisesRegex(Hold, "already_reserved"):
            adapter.run(self.root, self.job, adapter.plan(self.root, self.job)["approval"])
        self.assertEqual(self.exchange.call_count, 1)

    def test_removed_login_during_handoff_interrupts_the_exchange(self):
        self.exchange.side_effect = guarded_exchange
        self.job.update(role="implementation", task_id="implementation")
        item = adapter.plan(self.root, self.job)

        def change(plan, prompt, check, authorize):
            def handoff():
                self.login.rename(self.login.with_name("retired"))
                check()
                self.fail("continued with a missing login")
            authorize(handoff)

        with patch.object(isolation, "_exchange", change), self.assertRaisesRegex(Hold, "login_changed"):
            adapter.run(self.root, self.job, item["approval"])
        self.assertEqual(adapter.status(self.root, "one")["status"], "unknown")

    def test_lease_rechecks_revocation_and_login_rotation(self):
        item = dict(adapter="codex", runtime=isolation.fingerprint("codex"))
        with isolation._login_lease(item, lambda: None):
            with patch.object(isolation.time, "sleep", return_value=None):
                for_stop = iter([True, False])

                def active():
                    if not next(for_stop):
                        raise Hold("withdrawn", "run")

                with self.assertRaisesRegex(Hold, "withdrawn"), isolation._login_lease(item, active):
                    self.fail()
            self.login.write_text("rotated")
        with self.assertRaisesRegex(Hold, "unverified_runtime"), isolation._login_lease(item, lambda: None):
            self.fail()

    def test_hook_change_while_queued_stops_before_starting_child(self):
        lease = isolation._login_lease

        @contextmanager
        def changed(plan, check):
            with lease(plan, check):
                self.hooks.write_text('{"hooks":{}}')
                yield

        item = adapter.plan(self.root, self.job)
        self.exchange.side_effect = guarded_exchange
        with (patch.object(isolation, "_login_lease", changed),
              patch.object(isolation, "_exchange", side_effect=AssertionError) as child,
              self.assertRaisesRegex(Hold, "global_hooks")):
            adapter.run(self.root, self.job, item["approval"])
        child.assert_not_called()
        self.assertEqual(adapter.status(self.root, "one")["status"], "not_sent")

    def test_probe_command_only_uses_disposable_inputs(self):
        def examine(cmd, **kwargs):
            self.assertIn("--unshare-all", cmd)
            self.assertIn("--clearenv", cmd)
            self.assertNotIn("--share-net", cmd)
            self.assertNotIn(str(self.home), json.dumps(cmd))
            self.assertNotIn(str(self.root), json.dumps(cmd))
            self.assertEqual(kwargs["env"], {"PATH": "/usr/bin:/bin"})
            files = [Path(cmd[i + 1]) for i, arg in enumerate(cmd) if arg == "--ro-bind"
                     and cmd[i + 2].startswith(("/opt/", "/home/"))]
            self.assertEqual([p.read_bytes() for p in files], [b"placeholder", b"fixture"])
            return SimpleNamespace(returncode=0, stdout=b"isolated\n")

        # Exercise the actual builder while substituting only the final process call.
        probe = self.original_probe
        with patch.object(login_probe.subprocess, "run", side_effect=examine):
            for name in isolation._CLI:
                self.assertTrue(probe(name))
