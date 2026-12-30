"""Opt-in Linux integration test. Only synthetic CLIs are mounted in the child."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from thinkrelay import isolation, project, project_doctor
from thinkrelay.claude_failure import ClaudeFailure
from thinkrelay.environment import hook_findings
from thinkrelay.validation import Hold


# Synthetic fixture. Only one fixed test input can elicit a post-handshake event.
_PROBE = r'''#!/usr/bin/python3 -IBS
import json
import os
from pathlib import Path
import sys

def reply(**body):
    print(json.dumps(body), flush=True)

name = Path(sys.argv[0]).name
claude = name == "claude"
home = Path("/home/lab")
folder = home / (".claude" if claude else ".codex")
login = folder / (".credentials.json" if claude else "auth.json")
assert Path.home() == home and Path.cwd() == Path("/job")
assert not list(Path.cwd().iterdir())
assert set(home.iterdir()) == {folder} and set(folder.iterdir()) == {login}
assert login.read_text() == "synthetic-" + name
assert not Path("/opt", "codex" if claude else "claude").exists()
assert not any(Path(p).exists() for p in OUTSIDE)
assert not {"BOUNDARY_MARKER", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
            "THINKRELAY_LOGIN_SOURCE", "THINKRELAY_CLI_HOME"} & os.environ.keys()
for path in (login, sys.argv[0], "/job"):
    assert os.statvfs(path).f_flag & os.ST_RDONLY

args = sys.argv[1:]
if claude:
    assert os.environ["CLAUDE_CONFIG_DIR"] == str(folder) and "CODEX_HOME" not in os.environ
    assert args[:3] == ["--setting-sources", "", "--settings"]
    assert json.loads(args[3])["disableAllHooks"] is True
    assert json.loads(args[3])["fastMode"] is False
    if args[4:] == ["auth", "status", "--json"]:
        reply(loggedIn=True, authMethod="claude.ai", apiProvider="firstParty",
              subscriptionType="max", storedClaudeAiLogin=True,
              storedLoginOrganizationUuid="00000000-0000-0000-0000-000000000000")
        sys.exit(0)
    assert "--restricted" in args and "--strict-mcp-config" in args
    assert args[args.index("--tools") + 1] == ""
    request = json.loads(input())
    assert request["request"]["subtype"] == "initialize"
    if EXHAUSTED:
        reply(type="rate_limit_event", rate_limit_info=dict(status="rejected", isUsingOverage=False))
    catalog = [dict(value="opus", resolvedModel="claude-opus-5-6",
                    supportsEffort=True, supportedEffortLevels=["high"])]
    reply(type="control_response", response=dict(subtype="success",
          request_id=request["request_id"], response=dict(models=catalog)))
    line = sys.stdin.readline()
    if line:
        job = json.loads(line)
        assert job["type"] == "user" and job["message"]["content"] == "synthetic-boundary"
        reply(type="system", subtype="init", session_id=job["session_id"],
              model="claude-opus-5-6", tools=["private-fixture"], mcp_servers=[])
        sys.exit(0)
else:
    assert name == "codex" and os.environ["CODEX_HOME"] == str(folder)
    assert "CLAUDE_CONFIG_DIR" not in os.environ
    assert args[:3] == ["app-server", "--forced-login-method", "chatgpt"]
    assert "features.hooks=false" in args and "mcp_servers={}" in args
    profile = dict(modelProvider="openai", model="gpt-6.3-astra", reasoningEffort="high")
    data = {
        "initialize": {},
        "account/read": dict(account=dict(type="chatgpt", planType="pro")),
        "account/rateLimits/read": dict(ordinaryUsageAllowed=True,
                                        rateLimits=dict(primary=dict(usedPercent=99))),
        "model/list": dict(data=[dict(model="gpt-6.3-astra",
                                     supportedReasoningEfforts=[dict(reasoningEffort="high")])]),
        "thread/start": dict(approvalPolicy="never", sandbox=dict(type="readOnly"),
                             thread=dict(id="probe", ephemeral=True, **profile), **profile),
    }
    for index, method in enumerate((*data, "account/rateLimits/read")):
        result = data[method]
        request = json.loads(input())
        assert request["method"] == method
        if EXHAUSTED and index == len(data):
            result["rateLimits"]["primary"]["usedPercent"] = 100
        reply(id=request["id"], result=result)
        if method == "initialize":
            assert json.loads(input())["method"] == "initialized"

# Other cases end before the parent hands off any input.
assert sys.stdin.read() == ""
'''


class BeforePrompt(Exception):
    """The parent stops here even if the synthetic preflight was successful."""


@unittest.skipUnless(os.environ.get("THINKRELAY_TEST_BWRAP") == "1",
                     "requires a Linux host with working Bubblewrap and loopback")
class AdapterBoundary(unittest.TestCase):
    def setUp(self):
        # Parent directories created by mkdir(parents=True) inherit the test runner's umask.
        self.addCleanup(os.umask, os.umask(0o077))
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        self.home = self.base / "dedicated"
        self.shared = self.base / "shared"
        self.job = self.base / "checkout"
        for folder in (self.home, self.shared, self.job):
            folder.mkdir(mode=0o700)
        (self.job / "source.txt").write_text("outside")
        (self.shared / ".claude").mkdir(mode=0o700)
        self.add_declaration(self.shared / ".claude/settings.json")
        (self.shared / ".codex").mkdir()
        (self.shared / ".codex").chmod(0o770)
        self.enterContext(patch.dict(os.environ, dict(
            HOME=str(self.home), PATH="/usr/bin:/bin", LANG="C.UTF-8",
            THINKRELAY_LOGIN_SOURCE="dedicated",
            BOUNDARY_MARKER="outside", ANTHROPIC_API_KEY="dummy", OPENAI_API_KEY="dummy",
        ), clear=True))
        (self.home / ".local/bin").mkdir(parents=True)
        metadata = dict(oauthAccount=dict(hasExtraUsageEnabled=False,
                                         organizationUuid="00000000-0000-0000-0000-000000000000"))
        (self.home / ".claude.json").write_text(json.dumps(metadata))
        (self.home / ".claude.json").chmod(0o600)
        for name, login, _, version in isolation._CLI.values():
            binary = self.home / ".local/share" / version
            binary.parent.mkdir(parents=True)
            binary.write_text(_PROBE.replace("EXHAUSTED", "False").replace(
                "OUTSIDE", repr([str(self.base), str(self.job)])))
            binary.chmod(0o700)
            (self.home / ".local/bin" / name).symlink_to(binary)
            account = self.home / login
            account.parent.mkdir(mode=0o700)
            account.write_text("synthetic-" + name)
            account.chmod(0o600)

    def add_declaration(self, path):
        path.write_text('{"hooks":{}}')
        path.chmod(0o600)

    def snapshot(self):
        return {p.relative_to(self.base): (p.lstat().st_mode, p.lstat().st_ctime_ns,
                                          p.read_bytes() if p.is_file() else None)
                for p in self.base.rglob("*")}

    def check_child(self, adapter):
        def refuse(handoff):
            raise BeforePrompt

        model = "claude-opus-5-6" if adapter == "claude-code" else "gpt-6.3-astra"
        plan = dict(adapter=adapter, model=model, effort="high", run_id="probe",
                    runtime=isolation.fingerprint(adapter))
        with self.assertRaises(BeforePrompt):
            isolation.exchange(plan, None, lambda **_: None, refuse)

    def test_protocol_diagnostic_crosses_isolation(self):
        before = self.snapshot()
        plan = dict(adapter="claude-code", model="claude-opus-5-6", effort="high",
                    run_id="probe", runtime=isolation.fingerprint("claude-code"))
        with self.assertRaises(ClaudeFailure) as caught:
            isolation.exchange(plan, "synthetic-boundary", lambda **_: None, lambda handoff: handoff())
        self.assertEqual(caught.exception.record(),
                         dict(hold="claude_protocol", stage="response", check="tools"))
        self.assertEqual(caught.exception.diagnostic()["remote_delivery"], "unknown")
        self.assertEqual(self.snapshot(), before)

    def test_dedicated_home(self):
        before = self.snapshot()
        for _ in range(2):
            self.assertEqual(set(hook_findings(self.job, home=self.shared)),
                             {"global_hooks", "hook_config_unverified"})
            self.assertFalse(hook_findings(self.job, home=self.home))
            for adapter in ("claude-code", "codex"):
                with self.subTest(adapter=adapter):
                    self.check_child(adapter)
            self.assertEqual(self.snapshot(), before)

    def test_synthetic_settings_outside_child(self):
        # A negative control of the mount boundary only. Never authorize a job
        # on a home with findings, even if the isolated child passes this test.
        self.add_declaration(self.home / ".claude/settings.json")
        self.add_declaration(self.home / ".codex/hooks.json")
        self.assertIn("global_hooks", hook_findings(self.job, home=self.home))
        before = self.snapshot()
        for adapter in ("claude-code", "codex"):
            with self.subTest(adapter=adapter):
                self.check_child(adapter)
        self.assertEqual(self.snapshot(), before)

    def test_runtime_changed_before_start(self):
        for adapter, (_, login, _, _) in isolation._CLI.items():
            with self.subTest(adapter=adapter):
                expected = isolation.fingerprint(adapter)
                (self.home / login).chmod(0o644)
                with self.assertRaisesRegex(Hold, "unverified_runtime"):
                    isolation._command(adapter, expected)

    def test_group_writable_cli_parents_remain_blocked(self):
        for folder in (".local/bin", ".local/share"):
            directory = self.home / folder
            directory.chmod(0o775)
            for adapter in isolation._CLI:
                with self.subTest(folder=folder, adapter=adapter), self.assertRaisesRegex(
                        Hold, "unverified_runtime"):
                    isolation.fingerprint(adapter)
            directory.chmod(0o700)

    def test_separate_cli_origin_excludes_its_settings_and_neighbour_project(self):
        peer = self.base / "neighbour"
        peer.mkdir()
        (peer / "private.txt").write_text("synthetic-other-project")
        (self.home / ".local").rename(self.shared / ".local")
        for name, _, _, version in isolation._CLI.values():
            launcher = self.shared / ".local/bin" / name
            launcher.rename(launcher.with_suffix(".old"))
            binary = self.shared / ".local/share" / version
            launcher.symlink_to(binary)
            binary.write_text(_PROBE.replace("EXHAUSTED", "False").replace(
                "OUTSIDE", repr([str(p) for p in (self.job, self.shared, self.home, peer)])))
        with patch.dict(os.environ, THINKRELAY_CLI_HOME=str(self.shared)):
            before = self.snapshot()
            for adapter in isolation._CLI:
                with self.subTest(adapter=adapter):
                    self.check_child(adapter)
            self.assertEqual(self.snapshot(), before)

    def test_real_probes_do_not_authorize_unverified_reuse(self):
        subprocess.run(["/usr/bin/git", "init", "--template=", "-q"], cwd=self.job, check=True,
                       env={"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
        project.setup(self.job, project_id="synthetic")
        self.add_declaration(self.home / ".claude/settings.json")
        self.add_declaration(self.home / ".codex/hooks.json")
        opts = dict(include_home=True, details=True, check_layout=True, probe_isolation=True)
        before = self.snapshot()
        for mode in ("existing", "shared", "dedicated"):
            with self.subTest(mode=mode), patch.dict(os.environ, THINKRELAY_LOGIN_SOURCE=mode):
                result = project_doctor.diagnose_project(self.job, **opts)
                self.assertEqual(result["isolation_probe"], "verified")
                self.assertEqual(result["layout"]["status"], "layout_only")
                self.assertEqual(result["status"], "hold")
                self.assertFalse(result["launch_authorized"])
                self.assertEqual(result["plan"], "not_checked")
                runtime = result["runtime"]
                self.assertEqual(set(runtime["adapters"]), set(isolation._CLI))
                for report in runtime["adapters"].values():
                    self.assertEqual(report["isolation_probe"], "verified")
                    self.assertEqual(report["authentication"], "not_checked")
                if mode == "dedicated":
                    self.assertEqual(result["reasons"], ["global_hooks"])
                    self.assertEqual(runtime["global_hooks"], "detected")
                else:
                    self.assertEqual(result["reasons"], ["login_concurrency_unverified",
                                                         "login_refresh_unverified"])
                    self.assertEqual(runtime["global_hooks"], "excluded_in_probe")
                self.assertEqual(self.snapshot(), before)

    def test_limit_blocks_both_children_before_the_parent_hands_over_the_prompt(self):
        for adapter, (_, _, _, version) in isolation._CLI.items():
            with self.subTest(adapter=adapter):
                binary = self.home / ".local/share" / version
                binary.write_text(_PROBE.replace("EXHAUSTED", "True").replace(
                    "OUTSIDE", repr([str(self.base), str(self.job)])))
                reason = "codex_limit_reached" if adapter == "codex" else "claude_limit_reached"
                with self.assertRaisesRegex(Hold, reason):
                    self.check_child(adapter)
