"""No real accounts, agent executables or provider calls. Exercise plan and launch gates."""

from contextlib import chdir, redirect_stdout
from io import BytesIO, StringIO
import json
from unittest.mock import patch

from thinkrelay import adapter, cli, hub, isolation
from thinkrelay.isolation import fingerprint
from thinkrelay.validation import Hold
from test_adapter import Prepared

_ORG = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_REASON = "cachedExtraUsageDisabledReason"
_UNVERIFIED = "claude_extra_usage_unverified"


class PreparedRuntime(Prepared):
    def setUp(self):
        super().setUp()
        self.enterContext(chdir(self.root))
        self.stub.side_effect = fingerprint  # Use production checks on our synthetic HOME.
        self.exchange = self.enterContext(patch.object(isolation, "exchange",
                                                       side_effect=AssertionError("unexpected launch")))
        self.home.chmod(0o700)
        self.job.update(role="hub", task_id="hub", prompt="private-fixture")
        self.pair = dict(request_id="sample", goal="private-fixture", mode="files",
                         files=dict(implementation="count.py", test="test_count.py"),
                         expires_at=self.job["expires_at"])
        (self.home / ".local/bin").mkdir(parents=True)
        for name, login, _, version in isolation._CLI.values():
            path = self.home / ".local/share" / version
            path.parent.mkdir(parents=True)
            path.write_bytes(b"fixture only")
            path.chmod(0o700)
            (self.home / ".local/bin" / name).symlink_to(path)
            path = self.home / login
            path.parent.mkdir(mode=0o700)
            path.write_bytes(b"private-fixture")
            path.chmod(0o600)
        for path in self.home.rglob("*"):
            if path.is_dir():
                path.chmod(0o700)
        self.metadata = self.home / ".claude.json"
        self.account = dict(hasExtraUsageEnabled=False, organizationUuid=_ORG)
        self.save()

    def save(self, **extra):
        self.metadata.write_text(json.dumps(dict(oauthAccount=self.account, **extra)))
        self.metadata.chmod(0o600)

    def command(self, *args, data=None, code=2):
        with patch("sys.stdin") as stdin, redirect_stdout(StringIO()) as out:
            stdin.isatty.return_value = False
            stdin.buffer = BytesIO(json.dumps(data).encode())
            result = cli.main(list(args))
        self.assertEqual(result, code, out.getvalue())
        for sensitive in (_ORG, "private-fixture", str(self.home), str(self.root)):
            self.assertNotIn(sensitive, out.getvalue())
        return json.loads(out.getvalue())

    def assert_no_execution(self):
        self.exchange.assert_not_called()
        for folder in ("sessions", "artifacts"):
            self.assertEqual(list((self.root / ".thinkrelay" / folder).iterdir()), [])


class IncludedUsage(PreparedRuntime):
    def test_missing_reason_can_plan_but_never_grants_consent(self):
        for command, request in (("hub", self.pair), ("adapter", self.job)):
            with self.subTest(command=command):
                result = self.command(command, "plan", data=request, code=0)
                self.assertEqual(result["usage_policy"], "included_only")
                self.assertFalse(result["launch_authorized"])
                self.assertEqual(result["additional_cost_limit"], 0)
                self.assertNotIn("blocked_roles", result)
                self.assertNotIn("reason", result)
                self.assertEqual(len(result["approval"]), 64)
                if command == "hub":
                    self.assertEqual(result["max_calls"], 6)
                    self.assertEqual(len(result["profiles"]), 4)
                    self.assertIn("review", result["shared"])
                    self.assertFalse(result["merge_authorized"] or result["push_authorized"])
                for action in (("run", "resume") if command == "hub" else ("run",)):
                    self.assertEqual(self.command(command, action, "--approve", "0" * 64,
                                                  data=request)["reason"], "approval_mismatch")
        self.assert_no_execution()

    def test_new_policy_requires_fresh_approval_even_with_cached_reason(self):
        self.save(cachedExtraUsageDisabledReason="org_level_disabled")
        for command, request in (("hub", self.pair), ("adapter", self.job)):
            item = self.command(command, "plan", data=request, code=0)
            old = {k: v for k, v in item.items()
                   if k not in ("usage_policy", "launch_authorized", "approval")}
            previous = adapter.digest(adapter.encode(old))
            self.assertNotEqual(item["approval"], previous)
            for action in (("run", "resume") if command == "hub" else ("run",)):
                self.assertEqual(self.command(command, action, "--approve", previous,
                                              data=request)["reason"], "approval_mismatch")
        self.assert_no_execution()

    def test_opus_workers_without_reason_and_separate_codex_review(self):
        self.opus_configuration("xhigh")
        item = self.command("hub", "plan", data=self.pair, code=0)
        self.assertEqual(item["separation"], "vendor")
        self.assertEqual(item["usage_policy"], "included_only")
        self.assertEqual(len(item["approval"]), 64)
        for role, value in item["profiles"].items():
            reviewer = role == "reviewer"
            self.assertEqual(value["model"], "gpt-6.3-astra" if reviewer else "claude-opus-5-6")
            self.assertEqual(value["effort"], "xhigh" if role == "hub" else "high")
            self.assertEqual(value["runtime"], fingerprint(value["adapter"]))
        self.assert_no_execution()

    def test_runtime_change_between_roles_holds_the_whole_plan(self):
        def changing(name):
            try:
                return fingerprint(name)
            finally:
                if name == "claude-code":
                    self.save(cachedExtraUsageDisabledReason="org_level_disabled")

        self.stub.side_effect = changing
        self.assertEqual(self.command("hub", "plan", data=self.pair)["reason"], "plan_changed")
        self.assert_no_execution()

    def test_normal_plan_rechecks_evidence_and_stale_approval(self):
        self.save(cachedExtraUsageDisabledReason="org_level_disabled")
        item = self.command("hub", "plan", data=self.pair, code=0)
        single = self.command("adapter", "plan", data=self.job, code=0)
        self.assertEqual(len(item["approval"]), 64)
        self.assertEqual(item, hub.plan(self.root, self.pair))
        self.assertEqual(item["additional_cost_limit"], 0)
        self.account.pop("hasExtraUsageEnabled")
        self.save(cachedExtraUsageDisabledReason="org_level_disabled")
        for resume in (False, True):
            with self.assertRaisesRegex(Hold, _UNVERIFIED):
                hub.run(self.root, self.pair, item["approval"], resume=resume)
        with self.assertRaisesRegex(Hold, _UNVERIFIED):
            adapter.run(self.root, self.job, single["approval"])
        with self.assertRaisesRegex(Hold, _UNVERIFIED):
            isolation._command("claude-code", single["runtime"])
        self.account["hasExtraUsageEnabled"] = False
        self.save(cachedExtraUsageDisabledReason="org_level_disabled", updated=True)
        self.assertNotEqual(item["approval"], hub.plan(self.root, self.pair)["approval"])
        with self.assertRaisesRegex(Hold, "approval_mismatch"):
            hub.run(self.root, self.pair, item["approval"])
        self.assert_no_execution()

    def test_invalid_or_contradictory_evidence_prevents_planning(self):
        for fields, reason in (
            ({"hasExtraUsageEnabled": True}, "claude_extra_usage_enabled"),
            ({"hasExtraUsageEnabled": 0}, "claude_extra_usage_unverified"),
            ({"hasExtraUsageEnabled": None}, "claude_extra_usage_unverified"),
            ({"hasExtraUsageEnabled": "false"}, "claude_extra_usage_unverified"),
            ({"organizationUuid": "0" * 36}, "claude_organization_unverified"),
            ({"organizationUuid": None}, "claude_organization_unverified"),
        ):
            with self.subTest(fields=fields), patch.dict(self.account, fields):
                self.save()
                result = self.command("hub", "plan", data=self.pair)
                self.assertEqual(result["reason"], reason)
                self.assertNotIn("profiles", result)
        for value in (None, False, "", "private-fixture", [], {}):
            with self.subTest(value=value):
                self.save(**{_REASON: value})
                with self.assertRaisesRegex(Hold, "claude_extra_usage_reason_unverified"):
                    adapter.plan(self.root, self.job)
        for raw, reason in (
            ("{", "claude_metadata_invalid"),
            ('{"oauthAccount":{},"oauthAccount":{}}', "claude_metadata_invalid"),
            ('{"oauthAccount": {"hasExtraUsageEnabled":true,"hasExtraUsageEnabled":false}}',
             "claude_metadata_invalid"),
            ("{}", "claude_account_unverified"),
            ('{"oauthAccount":{}}', "claude_extra_usage_unverified"),
        ):
            self.metadata.write_text(raw)
            with self.assertRaisesRegex(Hold, reason):
                adapter.plan(self.root, self.job)
        self.metadata.rename(self.home / "previous")
        self.assertEqual(self.command("hub", "plan", data=self.pair)["reason"], "claude_metadata_missing")
        self.assert_no_execution()

    def test_missing_reason_never_masks_other_gates(self):
        self.assertEqual(self.command("hub", "check", code=0)["runtime"], "not_checked")
        other = self.home / ".codex/auth.json"
        other.write_bytes(b"")
        self.assertEqual(self.command("hub", "plan", data=self.pair)["reason"], "login_empty")
        other.rename(other.with_name("previous"))
        self.assertEqual(self.command("hub", "plan", data=self.pair)["reason"], "login_missing")
        self.config.write_text(self.config.read_text().replace("additional_cost_limit = 0",
                                                               "additional_cost_limit = 1"))
        self.assertEqual(self.command("hub", "plan", data=self.pair)["reason"], "cost_unverified")
        self.assert_no_execution()

    def test_lost_evidence_after_preflight_blocks_prompt(self):
        self.save(cachedExtraUsageDisabledReason="org_level_disabled")
        item = adapter.plan(self.root, self.job)

        def changed(plan, prompt, check, authorize):
            self.account["hasExtraUsageEnabled"] = True
            self.save(cachedExtraUsageDisabledReason="org_level_disabled")
            authorize()
            self.fail("prompt should not be authorized")

        self.exchange.side_effect = changed
        with self.assertRaisesRegex(Hold, "claude_extra_usage_enabled"):
            adapter.run(self.root, self.job, item["approval"])
        self.assertEqual(adapter.status(self.root, self.job["run_id"])["status"], "not_sent")

    def test_layout_is_opt_in_and_separate_from_cost(self):
        args = ("doctor", "--project", "--include-home")
        self.assertNotIn("layout", self.command(*args, code=0))
        for flags in ((), ("--project",), ("--include-home",)):
            result = self.command("doctor", *flags, "--check-layout")
            self.assertEqual(result["reason"], "layout_requires_project_and_home")
        self.assertEqual(self.command(*args, "--check-layout", "--check-layout")["reason"],
                         "duplicate_argument")
        with patch.object(isolation, "_runtime", side_effect=AssertionError("runtime access")):
            result = self.command(*args, "--check-layout", code=0)
            self.assertEqual(result["layout"]["status"], "layout_only")
            self.assertEqual(result["plan"], "not_checked")
            self.assertFalse(result["launch_authorized"])
            self.assertTrue(result["guidance"])
        self.assertIn("approval", self.command("hub", "plan", data=self.pair, code=0))
        self.metadata.rename(self.home / "previous")
        (self.home / ".claude/settings.json").write_text('{"hooks":{}}')
        (self.home / ".claude/settings.json").chmod(0o600)
        result = self.command(*args, "--check-layout", "--details")
        self.assertEqual(result["reasons"], ["global_hooks", "layout_unverified"])
        self.assertEqual(result["layout"]["findings"][0]["component"], "metadata")
        self.assert_no_execution()
