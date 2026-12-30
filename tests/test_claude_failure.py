"""Local protocol diagnostics, including the ambiguous dev6 briefs failure."""

from contextlib import chdir, redirect_stdout
from io import StringIO
import json
import os
from unittest.mock import patch

import test_adapter
import test_claude_adapter as fixture
from thinkrelay import adapter, cli, hub, isolation
from thinkrelay.claude_failure import ClaudeFailure
from thinkrelay.validation import Hold


class Diagnostics(test_adapter.Prepared):
    def setUp(self):
        super().setUp()
        self.enterContext(chdir(self.root))
        self.opus_configuration()
        self.enterContext(patch.object(hub.hub_check, "available", return_value=True))
        self.job.update(prompt=fixture.SECRET)
        self.flow = dict(request_id="ticket", mode="files", goal=fixture.SECRET,
                         files=dict(implementation="feature.py", test="test_feature.py"),
                         expires_at=self.job["expires_at"])
        self.run = "flow-ticket-briefs"
        self.folder = self.root / ".thinkrelay/sessions" / ("run-" + self.run)

    def invoke(self, args, code, job=None):
        output = StringIO()
        with redirect_stdout(output), patch.object(cli, "_read_stdin", return_value=job):
            self.assertEqual(cli.main(args), code)
        for secret in (str(self.root), fixture.SECRET, str(self.home), "approval"):
            self.assertNotIn(secret, output.getvalue())
        return json.loads(output.getvalue())

    def simulate(self, stage, check, sent, reason="claude_protocol", *, event=None):
        def fail(plan, prompt, guard, authorize):
            # The parent has recorded intent before the child returns from receive().
            authorize()
            case = fixture.AdapterTests()
            try:
                case.setUp()
                case.use_opus("high")
                if stage == "before_input":
                    def pending():
                        case.script.pending.extend(fixture.encode(dict(type="system", subtype=fixture.SECRET)))
                        return prompt
                    case.receive.side_effect = pending
                elif stage == "input_write":
                    def interrupted(fd, data):
                        if json.loads(bytes(data))["type"] == "user":
                            raise BrokenPipeError(fixture.SECRET)
                        return case.script.write(fd, data)
                    case.enterContext(patch.object(os, "write", interrupted))
                elif stage == "observation":
                    case.script.facts = []
                elif event is not None:
                    case.script.events.insert(1, event)
                elif stage == "response":
                    case.script.initial["tools"] = [fixture.SECRET]
                elif stage == "exit":
                    case.script.exit_code = 1
                with self.assertRaises(ClaudeFailure) as caught:
                    case.call(model=fixture.OPUS)
                self.assertEqual(sum(x["type"] == "user" for x in case.script.sent), sent)
                wire = fixture.encode(caught.exception.record())
                self.assertNotIn(fixture.SECRET.encode(), wire)
            finally:
                case.doCleanups()
            isolation._failure(wire, "adapter_failed", "claude-code")

        args = ["--approve", hub.plan(self.root, self.flow)["approval"]]
        with patch.object(isolation, "exchange", side_effect=fail) as calls:
            failure = self.invoke(["hub", "run", *args], 2, self.flow)
            self.assertEqual((failure["reason"], failure["hub_stage"]), (reason, "briefs"))
            diagnostic = failure["diagnostic"]
            cli_input = "written" if sent else "not_started"
            if stage == "input_write":
                cli_input = "write_attempted"
            self.assertEqual(diagnostic, dict(stage=stage, check=check,
                cli_input=cli_input, remote_delivery="unknown",
                next_action="reconcile_original", retry=False, resume_authorized=False,
                launch_authorized=False))
            record = self.folder / "diagnostic"
            self.assertEqual(record.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(fixture.SECRET, record.read_text())
            self.assertNotIn(args[1], record.read_text())
            self.assertEqual({p.name for p in self.folder.iterdir()}, {"plan", "intent", "diagnostic"})
            state = self.invoke(["adapter", "status", "--run-id", self.run], 0)
            self.assertEqual(state["status"], "unknown")
            expected = dict(diagnostic, reason=reason)
            self.assertEqual(state["diagnostic"], expected)
            summary = self.invoke(["hub", "status", "--request-id", "ticket"], 0)
            self.assertEqual(summary["unconfirmed"], ["briefs"])
            self.assertEqual(summary["holds"], {"briefs": reason})
            self.assertEqual(summary["diagnostics"], {"briefs": expected})
            self.assertFalse(summary["complete"])
            view = self.invoke(["watch", "--request-id", "ticket", "--json"], 0)
            self.assertFalse(view["launch_authorized"])
            row = view["flows"][0]["stages"][0]
            self.assertEqual(row["diagnostic"]["check"], check)
            self.assertEqual(row["diagnostic"]["remote_delivery"], "unknown")
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(cli.main(["watch", "--request-id", "ticket", "--once"]), 0)
            self.assertIn(stage + " / " + check, out.getvalue())
            self.assertNotIn(fixture.SECRET, out.getvalue())
            self.invoke(["hub", "resume", *args], 2, self.flow)
            calls.assert_called_once()

    def test_pre_write_notice(self):
        self.simulate("before_input", "notice", 0)

    def test_broken_pipe_cannot_establish_non_delivery(self):
        self.simulate("input_write", "io", 0, "claude_exchange_failed")

    def test_missing_observation(self):
        self.simulate("observation", "observation", 1, "claude_missing_observation")

    def test_unexpected_tool(self):
        self.simulate("response", "tools", 1)

    def test_private_notice_during_briefs_remains_unknown_through_watch_and_resume(self):
        self.simulate("response", "after_init_unknown", 1,
                      event=dict(type="system", subtype=fixture.SECRET, detail=fixture.SECRET))

    def test_blocked_banner_during_briefs_keeps_only_the_category(self):
        self.simulate("response", "after_init_blocked", 1, event=dict(
            type="system", subtype="informational", prevent_continuation=True,
            level="warning", content=fixture.SECRET))

    def test_retry_diagnostic_survives_hub_and_observer_without_replay(self):
        self.simulate("response", "after_init_api_retry_http_529_overloaded", 1, event=dict(
            type="system", subtype="api_retry", error_status=529, error="overloaded",
            attempt=1, max_retries=2, retry_delay_ms=1, message=fixture.SECRET))

    def test_401_after_valid_local_sign_in_does_not_authorize_a_replay(self):
        # Status and initialization pass. The remote error cannot identify
        # why the credential was refused or whether the request was handled.
        self.simulate("response", "after_init_api_retry_http_401_authentication_failed", 1,
                      event=dict(type="system", subtype="api_retry", error_status=401,
                                 error="authentication_failed", message=fixture.SECRET))

    def test_legacy_init_diagnostic_read_only(self):
        def fail(item, prompt, check, authorize):
            authorize()
            raise ClaudeFailure("claude_protocol", "response", "init")

        with self.assertRaises(ClaudeFailure):
            self.call(fail)
        path = self.root / ".thinkrelay/sessions/run-one/diagnostic"
        before = path.read_bytes()
        state = adapter.status(self.root, "one")
        self.assertEqual(state["diagnostic"]["check"], "init")
        self.assertEqual(state["status"], "unknown")
        self.assertEqual(path.read_bytes(), before)

    def test_exit_after_result(self):
        self.simulate("exit", "exit_status", 1)

    def test_wrong_record_or_intent_is_held_without_echoing_it(self):
        self.simulate("response", "tools", 1)
        path = self.folder / "diagnostic"
        good = path.read_bytes()
        for bad in (good.replace(b"tools", b"mcp"), good.replace(b"tools", fixture.SECRET.encode()),
                    good + b" ", b"[]", b"", b'{"failure":null}'):
            path.write_bytes(bad)
            with self.assertRaisesRegex(Hold, "invalid_diagnostic"):
                adapter.status(self.root, self.run)
            self.assertEqual(self.invoke(["hub", "status", "--request-id", "ticket"], 2)["reason"],
                             "invalid_diagnostic")
        path.write_bytes(good)
        (self.folder / "intent").write_bytes(b"{}")
        with self.assertRaisesRegex(Hold, "invalid_diagnostic"):
            adapter.status(self.root, self.run)

    def test_conflicting_preflight_marker_and_permissions(self):
        self.simulate("exit", "exit_status", 1)
        record = self.folder / "diagnostic"
        record.chmod(0o644)
        with self.assertRaisesRegex(Hold, "invalid_diagnostic"):
            adapter.status(self.root, self.run)
        record.chmod(0o600)
        (self.folder / "not_sent").write_bytes(b"preflight\n")
        with self.assertRaisesRegex(Hold, "invalid_diagnostic"):
            adapter.status(self.root, self.run)

    def test_old_unknown_without_diagnostic_is_not_reclassified(self):
        def lost(item, prompt, check, authorize):
            authorize()
            raise Hold("claude_protocol", "adapter")

        with self.assertRaisesRegex(Hold, "claude_protocol"):
            self.call(lost)
        self.assertEqual(adapter.status(self.root, "one"),
                         dict(run_id="one", status="unknown", stop_requested=False, retry=False))

    def test_preflight_is_not_sent_and_gives_no_authority(self):
        def preflight(*args):
            raise ClaudeFailure("claude_auth_unverified", "auth", "account")

        with self.assertRaises(ClaudeFailure):
            self.call(preflight)
        report = adapter.status(self.root, "one")
        self.assertEqual(report["status"], "not_sent")
        self.assertEqual(report["diagnostic"]["remote_delivery"], "not_sent")
        self.assertFalse(report["diagnostic"]["retry"])
        self.assertFalse(report["diagnostic"]["resume_authorized"])
        with self.assertRaisesRegex(Hold, "already_reserved"):
            self.call(preflight)

    def test_reject_unknown_values_cross_product_and_parent_only_fields(self):
        valid = dict(hold="claude_protocol", stage="response", check="session")
        for bad in (dict(valid, stage="save_proof", check="evidence"),
                    dict(valid, check=fixture.SECRET), dict(valid, hold=fixture.SECRET),
                    dict(valid, stage=[]), dict(valid, check="notice"), dict(valid, extra=True),
                    dict(valid, check="before_init_" + fixture.SECRET),
                    dict(valid, check="after_init_api_retry_http_529_" + fixture.SECRET),
                    dict(valid, check="after_init_api_retry_http_499_unknown"),
                    dict(valid, stage="auth", check="after_init_warning"),
                    dict(valid, hold="claude_limit_reached", check="after_init_unknown"),
                    dict(hold="secret_material")):
            with self.assertRaisesRegex(Hold, "invalid_diagnostic"):
                isolation._failure(fixture.encode(bad), "adapter_failed", "claude-code")
        with self.assertRaisesRegex(Hold, "invalid_diagnostic"):
            isolation._failure(fixture.encode(valid), "adapter_failed", "codex")
        with self.assertRaisesRegex(Hold, "invalid_diagnostic"):
            isolation._failure(b'{"check":"other",' + fixture.encode(valid)[1:],
                               "adapter_failed", "claude-code")

    def test_evidence_writes_are_distinguished_and_never_allow_resume(self):
        original = adapter._create

        def response(item, prompt, check, authorize):
            authorize()
            record = {k: item[k] for k in ("vendor", "model", "effort", "run_id")}
            return dict(session_digest="c"*64, begin_ns=1, end_ns=3, output="fixture",
                        records=[dict(record, source="api_request", at_ns=2)])

        for target in ("artifact", "proof"):
            def failing(fd, name, data):
                if name == target:
                    raise OSError(fixture.SECRET)
                original(fd, name, data)
            self.job["run_id"] = target
            with patch.object(adapter, "_create", failing), self.assertRaises(ClaudeFailure):
                self.call(response)
            state = adapter.status(self.root, target)
            self.assertEqual(state["diagnostic"]["stage"], "save_" + target)
            self.assertFalse(state["diagnostic"]["resume_authorized"])
            self.assertEqual(state["status"], "unknown")
            self.assertNotIn(fixture.SECRET, json.dumps(state))
