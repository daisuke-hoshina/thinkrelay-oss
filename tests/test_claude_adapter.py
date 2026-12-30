"""CLI、認証、HTTP 接続を用いず、合成のパイプとメモリ上の OTLP で検証する。"""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from email.message import Message
import hashlib
from io import BytesIO, StringIO
import json
import os
import time
import unittest
from unittest.mock import Mock, patch

from thinkrelay import claude_adapter as adapter
from thinkrelay.profiles import confirm_observation
from thinkrelay.validation import Hold


MODEL = "claude-sonnet-5-6"
OPUS = "claude-opus-5-6"
REQUEST = dict(organization=hashlib.sha256(b"owner").hexdigest(), model=MODEL, effort="high", run_id="work-1")
SECRET = "private-synthetic-example"


def packet(stamp, facts):
    attrs = [dict(key=k, value=dict(stringValue=v)) for k, v in facts.items()]
    row = dict(timeUnixNano=str(stamp), attributes=attrs)
    return dict(resourceLogs=[dict(scopeLogs=[dict(logRecords=[row])])])


def encode(value):
    return json.dumps(value, ensure_ascii=False).encode() + b"\n"


class Script:
    """親からの送信ごとに応答を生成する。OS のファイルやソケットには接続しない。"""

    def __init__(self):
        self.auth = dict(loggedIn=True, authMethod="claude.ai", apiProvider="firstParty",
                         subscriptionType="max", email=SECRET, storedClaudeAiLogin=True,
                         storedLoginOrganizationUuid="owner")
        self.account = dict(subscriptionType="max", apiProvider="firstParty", apiKeySource="none")
        self.models = [dict(value="sonnet", resolvedModel=MODEL, supportsEffort=True,
                            supportedEffortLevels=["high", "medium"])]
        self.initial = dict(type="system", subtype="init", tools=[], mcp_servers=[], model=MODEL)
        self.message = dict(role="assistant", model=MODEL, content=[dict(type="text", text="回答")])
        self.assistant = dict(type="assistant", message=self.message)
        self.result = dict(type="result", subtype="success", is_error=False, num_turns=1,
                           stop_reason="end_turn", result="回答", permission_denials=[], modelUsage={MODEL: {}})
        self.events = [self.initial, self.assistant, self.result]
        self.facts = [{"event.name": "api_request", "query_source": "sdk", "model": MODEL, "effort": "high"}]
        self.stamp = None
        self.raw = None
        self.timeout = None
        self.exit_code = 0
        self.setup_id = None
        self.before = []
        self.after_init = []
        self.children = []
        self.requests = []
        self.sent = []
        self.pending = bytearray()

    @contextmanager
    def collect(self, observation):
        self.observation = observation
        yield "http://127.0.0.1:1/synthetic"

    def open(self, argv, **kwargs):
        self.requests.append((argv, kwargs))
        auth = "auth" in argv
        child = Mock()
        self.children.append(child)
        child.poll.return_value = None

        def wait(timeout):
            child.poll.return_value = 0 if auth else self.exit_code
            return child.poll.return_value

        child.wait.side_effect = wait
        if auth:
            self.pending.extend(encode(self.auth))
        else:
            self.session = argv[argv.index("--session-id") + 1]
        return child

    def ready(self, read, write, _errors, _timeout):
        if read and _timeout == 0 and not self.pending:
            return [], [], []
        if self.timeout == "write" and write or self.timeout == "read" and read and len(self.children) == 2:
            return [], [], []
        return read, write, []

    def read(self, fd, length):
        result = self.pending[:length]
        del self.pending[:length]
        return bytes(result)

    def write(self, fd, data):
        sent = json.loads(bytes(data))
        self.sent.append(sent)
        if sent["type"] == "control_request":
            for event in self.before:
                self.pending.extend(encode(event))
            reply = dict(subtype="success", request_id=self.setup_id or sent["request_id"],
                         response=dict(models=self.models, account=self.account))
            self.pending.extend(encode(dict(type="control_response", response=reply)))
            for event in self.after_init:
                self.pending.extend(encode(event))
        else:
            for facts in self.facts:
                attributes = {"session.id": self.session} | facts
                self.observation.ingest(encode(packet(self.stamp or time.time_ns(), attributes)))
            if self.raw is not None:
                self.pending.extend(self.raw)
            else:
                for event in self.events:
                    self.pending.extend(encode({"session_id": self.session} | event))
        return len(data)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.script = s = Script()
        self.receive = Mock(return_value=SECRET)
        self.enterContext(patch.object(adapter, "_collect", s.collect))
        self.enterContext(patch.object(adapter.subprocess, "Popen", side_effect=s.open))
        self.enterContext(patch.object(adapter, "select", s.ready))
        self.enterContext(patch.object(os, "read", s.read))
        self.enterContext(patch.object(os, "write", s.write))
        self.enterContext(patch.object(os, "set_blocking"))

    def test_different_stored_organization_never_receives_payload(self):
        self.script.auth["storedLoginOrganizationUuid"] = "someone-else"
        self.hold(received=0)

    def test_different_active_organization_never_receives_payload(self):
        self.script.auth["orgId"] = "someone-else"
        self.hold(received=0)

    def call(self, **changes):
        stream = StringIO()
        try:
            with redirect_stdout(stream), redirect_stderr(stream):
                return adapter.exchange(receive=self.receive, **(REQUEST | changes))
        finally:
            self.assertEqual(stream.getvalue(), "")
            for proc in self.script.children:
                self.assertTrue(proc.stdin.close.called and proc.stdout.close.called and proc.wait.called)

    def hold(self, *, received=1, **changes):
        with self.assertRaises(Hold) as caught:
            self.call(**changes)
        self.assertNotIn(SECRET, repr(caught.exception))
        self.assertEqual(self.receive.call_count, received)
        users = [msg for msg in self.script.sent if msg["type"] == "user"]
        self.assertLessEqual(len(users), received)
        self.assertLessEqual(len(self.script.children), 2)

    def test_single_turn_observed_at_request_scope(self):
        result = self.call()
        self.receive.assert_called_once_with()
        self.assertEqual(set(result), {"output", "session_digest", "begin_ns", "end_ns", "records"})
        self.assertEqual(result["output"], "回答")
        self.assertEqual(result["session_digest"], hashlib.sha256(self.script.session.encode()).hexdigest())
        self.assertNotIn(self.script.session, repr(result))
        self.assertNotIn(SECRET, repr(result))
        proof = confirm_observation(dict(vendor="Anthropic", model=MODEL, effort="high"),
                                    run_id=REQUEST["run_id"], minimum="request", begin_ns=result["begin_ns"],
                                    end_ns=result["end_ns"], records=result["records"])
        self.assertEqual(proof["scope"], "request")
        control, user = self.script.sent
        self.assertEqual(control["request"], {"subtype": "initialize"})
        self.assertEqual(user, dict(type="user", parent_tool_use_id=None, session_id=self.script.session,
                                    message=dict(role="user", content=SECRET)))

    def test_fixed_environment_and_restricted_settings(self):
        with patch.dict(os.environ, ANTHROPIC_API_KEY=SECRET, ANTHROPIC_BASE_URL=SECRET, HTTPS_PROXY=SECRET):
            self.call()
        for argv, options in self.script.requests:
            self.assertEqual(argv[0], "/opt/claude")
            self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
            settings = json.loads(argv[argv.index("--settings") + 1])
            self.assertIs(settings["disableAllHooks"], True)
            self.assertIs(settings["autoMemoryEnabled"], False)
            self.assertIs(settings["fastMode"], False)
            self.assertEqual(options["cwd"], "/job")
            self.assertEqual(options["env"]["HOME"], "/home/lab")
            self.assertEqual(options["env"]["CLAUDE_CODE_MAX_RETRIES"], "0")
            self.assertNotIn(SECRET, repr((argv, options)))
        auth, active = self.script.requests
        self.assertEqual(auth[0][-3:], ["auth", "status", "--json"])
        for flag in ("--restricted", "--strict-mcp-config", "--no-session-persistence", "--no-chrome"):
            self.assertIn(flag, active[0])
        for key, expected in (("--tools", ""), ("--permission-mode", "dontAsk"),
                              ("--model", MODEL), ("--effort", "high"), ("--max-turns", "1")):
            self.assertEqual(active[0][active[0].index(key) + 1], expected)

    def test_invalid_input_never_starts_client(self):
        for changes in (dict(run_id="unknown"), dict(model="default"), dict(model="sonnet"),
                        dict(effort="other"), dict(model="--help")):
            with self.subTest(changes=changes):
                self.hold(received=0, **changes)
                self.assertEqual(self.script.children, [])

    def test_authentication_and_plan_before_initialize(self):
        for key, value in (("loggedIn", 1), ("authMethod", "apiKey"), ("subscriptionType", None),
                           ("apiProvider", "thirdParty")):
            with self.subTest(key=key), patch.dict(self.script.auth, {key: value}):
                self.script.children.clear()
                self.hold(received=0)
                self.assertEqual(len(self.script.children), 1)

    def test_expired_sign_in_never_starts_a_session_or_requests_another_login(self):
        self.script.auth.update(loggedIn=False, error=SECRET)
        self.hold(received=0)
        self.assertEqual(len(self.script.requests), 1)
        self.assertEqual(self.script.requests[0][0][-3:], ["auth", "status", "--json"])
        self.assertEqual(self.script.sent, [])

    def test_account_contradiction(self):
        self.script.account["apiKeySource"] = "env"
        self.hold(received=0)

    def test_explicit_extra_usage_in_login_or_session_blocks_input(self):
        for account in (self.script.auth, self.script.account):
            with patch.dict(account, hasExtraUsageEnabled=True):
                self.script.children.clear()
                with self.assertRaisesRegex(Hold, "claude_cost_unverified"):
                    self.call()
                self.receive.assert_not_called()

    def test_wrong_initialization_id(self):
        self.script.setup_id = "other"
        self.hold(received=0)

    def test_ambiguous_model(self):
        self.script.models *= 2
        self.hold(received=0)

    def use_opus(self, effort):
        s = self.script
        entry = dict(value="opus", resolvedModel=OPUS, supportsEffort=True,
                     supportedEffortLevels=["low", "medium", "high", "xhigh", "max"])
        s.models.extend([dict(entry, value="default"), entry])
        s.initial.update(model=OPUS)
        s.message.update(model=OPUS)
        s.result.update(modelUsage={OPUS: {}})
        s.facts[0].update(model=OPUS, effort=effort)
        return entry

    def test_opus_high_checks_exact_request_and_observation(self):
        self.use_opus("high")
        record, = self.call(model=OPUS)["records"]
        args = self.script.requests[-1][0]
        self.assertEqual(args[args.index("--model") + 1], OPUS)
        self.assertEqual((record["model"], record["effort"]), (OPUS, "high"))
        self.receive.assert_called_once_with()

    def test_opus_xhigh_does_not_use_sonnet_efforts(self):
        self.use_opus("xhigh")
        record, = self.call(model=OPUS, effort="xhigh")["records"]
        self.assertEqual(record["effort"], "xhigh")

    def test_opus_cannot_borrow_another_models_effort(self):
        self.use_opus("high")["supportedEffortLevels"] = ["medium"]
        self.hold(model=OPUS, received=0)

    def test_catalog_must_resolve_exact_id_before_receive(self):
        entry = self.use_opus("high")
        for resolved in (None, MODEL, "claude-opus-5-5"):
            entry.update(resolvedModel=resolved)
            self.script.children.clear()
            self.hold(model=OPUS, received=0)

    def test_default_entry_does_not_prove_opus(self):
        self.use_opus("high")
        self.script.models.pop()
        self.hold(model=OPUS, received=0)

    def test_sonnet_alias_must_resolve_exact_id(self):
        self.script.models[0]["resolvedModel"] = OPUS
        self.hold(received=0)

    def test_opus_observation_may_not_fall_back_to_sonnet(self):
        self.use_opus("high")
        self.script.facts[0]["model"] = MODEL
        self.hold(model=OPUS)

    def test_opus_rejects_effort_downgrade(self):
        self.use_opus("xhigh")
        self.script.facts[0]["effort"] = "high"
        self.hold(model=OPUS, effort="xhigh")

    def test_opus_requires_authenticated_subscription(self):
        self.use_opus("high")
        self.script.auth["subscriptionType"] = "other"
        self.hold(model=OPUS, received=0)
        self.assertEqual(len(self.script.requests), 1)

    def test_missing_effort(self):
        self.script.models[0]["supportedEffortLevels"] = ["medium"]
        self.hold(received=0)

    def test_unresponsive_initializer(self):
        self.script.timeout = "read"
        self.hold(received=0)
        self.script.children[-1].kill.assert_called_once()

    def test_unresponsive_input(self):
        self.script.timeout = "write"
        self.hold(received=0)
        self.script.children[-1].kill.assert_called_once()

    def test_probe_exception_closes_initialized_process_without_prompt(self):
        self.receive.side_effect = RuntimeError("probe")
        with self.assertRaisesRegex(RuntimeError, "probe"):
            self.call()
        self.receive.assert_called_once()
        self.assertEqual(len(self.script.sent), 1)
        self.script.children[-1].kill.assert_called_once()

    def test_slash_command_not_sent(self):
        self.receive.return_value = "  /compact"
        self.hold()
        self.assertEqual(len(self.script.sent), 1)

    def test_ui_before_initialize_and_thinking_during_turn(self):
        self.script.account["subscriptionType"] = "Claude Max"
        ui = dict(type="system", subtype="ui_invalidate")
        tokens = dict(type="system", subtype="thinking_tokens")
        self.script.before = [ui]
        self.script.events[1:1] = [ui, tokens, tokens]
        self.assertEqual(self.call()["output"], "回答")

    def test_ui_notification_from_another_session(self):
        self.script.before = [dict(type="system", subtype="ui_invalidate", session_id=SECRET)]
        self.hold(received=0)

    def test_thinking_before_user_turn_not_accepted(self):
        self.script.before = [dict(type="system", subtype="thinking_tokens")]
        self.hold(received=0)

    def test_foreign_session_during_thinking(self):
        self.script.events.insert(1, dict(type="system", subtype="thinking_tokens", session_id=SECRET))
        self.hold()

    def test_no_fallback_to_requested_effort(self):
        self.script.facts[0].pop("effort")
        self.hold()

    def test_missing_telemetry(self):
        self.script.facts.clear()
        self.hold()

    def test_multiple_api_requests(self):
        self.script.facts *= 2
        self.hold()

    def test_telemetry_mismatch(self):
        self.script.facts[0]["effort"] = "low"
        self.hold()

    def test_telemetry_source_must_be_sdk(self):
        self.script.facts[0]["query_source"] = "compact"
        self.hold()

    def test_api_error_invalidates_success(self):
        self.script.facts.append({"event.name": "api_error"})
        self.hold()

    def test_foreign_session_telemetry(self):
        self.script.facts[0]["session.id"] = SECRET
        self.hold()

    def test_stale_observation(self):
        self.script.stamp = 1000000000000000000
        self.hold()

    def test_quota_event_allowed_when_present(self):
        rate = dict(status="allowed", isUsingOverage=False)
        self.script.events.insert(1, dict(type="rate_limit_event", rate_limit_info=rate))
        self.assertEqual(self.call()["output"], "回答")

    def test_warning_with_remaining_included_usage_is_not_a_stop(self):
        event = dict(type="rate_limit_event",
                     rate_limit_info=dict(status="allowed_warning", isUsingOverage=False))
        self.script.before.append(event)
        self.script.after_init.append(event)
        self.script.events.insert(1, event)
        self.assertEqual(self.call()["output"], "回答")

    def test_limit_in_same_read_as_initialize_prevents_prompt_handoff(self):
        self.script.after_init.append(dict(type="rate_limit_event",
                                           rate_limit_info=dict(status="rejected", isUsingOverage=False)))
        with self.assertRaisesRegex(Hold, "claude_limit_reached"):
            self.call()
        self.receive.assert_not_called()
        self.assertEqual([s["type"] for s in self.script.sent], ["control_request"])

    def test_overage_during_parent_handoff_prevents_user_message(self):
        def handoff():
            quota = dict(status="allowed", isUsingOverage=True)
            self.script.pending.extend(encode(dict(type="rate_limit_event", rate_limit_info=quota)))
            return SECRET

        self.receive.side_effect = handoff
        with self.assertRaisesRegex(Hold, "claude_cost_unverified"):
            self.call()
        self.assertEqual([s["type"] for s in self.script.sent], ["control_request"])

    def test_rate_limit_after_submission_does_not_retry(self):
        self.script.assistant["error"] = "rate_limit"
        with self.assertRaisesRegex(Hold, "claude_limit_reached"):
            self.call()
        self.assertEqual([s["type"] for s in self.script.sent], ["control_request", "user"])

    def test_quota_rejected(self):
        rate = dict(status="rejected", isUsingOverage=False)
        self.script.events.insert(1, dict(type="rate_limit_event", rate_limit_info=rate))
        self.hold()

    def test_overage_in_use(self):
        rate = dict(status="allowed", isUsingOverage=True)
        self.script.events.insert(1, dict(type="rate_limit_event", rate_limit_info=rate))
        self.hold()

    def test_overage_unconfirmed_in_received_event(self):
        rate = dict(status="allowed")
        self.script.events.insert(1, dict(type="rate_limit_event", rate_limit_info=rate))
        self.hold()

    def test_contradictory_assistant_effort(self):
        self.script.message["effort"] = "low"
        self.hold()

    def test_unexpected_tool(self):
        self.script.initial["tools"] = ["Read"]
        self.hold()

    def test_unexpected_server(self):
        self.script.initial["mcp_servers"] = [SECRET]
        self.hold()

    def test_unexpected_tool_block(self):
        self.script.message["content"].append(dict(type="tool_use", input=SECRET))
        self.hold()

    def test_duplicate_text(self):
        self.script.message["content"] *= 2
        self.hold()

    def test_foreign_session_result(self):
        self.script.result["session_id"] = SECRET
        self.hold()

    def test_unexpected_model_on_assistant(self):
        self.script.message["model"] = "other"
        self.hold()

    def test_result_not_the_observed_text(self):
        self.script.result["result"] = SECRET
        self.hold()

    def test_excess_turns(self):
        self.script.result["num_turns"] = 2
        self.hold()

    def test_reported_error(self):
        self.script.result["is_error"] = True
        self.hold()

    def test_no_result(self):
        self.script.events.pop()
        self.hold()

    def test_trailing_second_result(self):
        self.script.events.append(self.script.result)
        self.hold()

    def test_nonzero_exit_after_success(self):
        self.script.exit_code = 1
        self.hold()

    def test_duplicate_json_keys(self):
        self.script.raw = b'{"type":"assistant","type":"result"}\n'
        self.hold()

    def test_invalid_utf8(self):
        self.script.raw = b'\xff\n'
        self.hold()

    def test_size_limit(self):
        self.script.raw = b"x" * (2 * 1024 * 1024 + 1)
        self.hold()

    def test_output_utf8_byte_boundary(self):
        self.script.message["content"][0]["text"] = self.script.result["result"] = "é" * 32768
        self.assertEqual(len(self.call()["output"]), 32768)

    def test_output_byte_over_limit(self):
        self.script.message["content"][0]["text"] = self.script.result["result"] = "é" * 32768 + "x"
        self.hold()

    def test_unusable_prompt_and_output(self):
        for text in ("", "  \t", "a\0b", "\ud800", "é" * 32769):
            with self.subTest(length=len(text)):
                self.assertFalse(adapter._text(text))

    def test_blank_output(self):
        self.script.message["content"][0]["text"] = self.script.result["result"] = " \n"
        self.hold()

    def test_conflicting_plans_block_prompt_read(self):
        self.script.account["subscriptionType"] = "Claude Pro"
        self.hold(received=0)

    def test_invalid_prompt_surrogate_stops_before_send(self):
        self.receive.return_value = "\ud800"
        self.hold()
        self.assertEqual(len(self.script.sent), 1)


class ReceiverTests(unittest.TestCase):
    """HTTP 受信側の検査。ソケットを作らず合成バイト列だけを渡す。"""

    def setUp(self):
        obs = self.obs = adapter._Observation("s")
        handler = self.handler = object.__new__(adapter._Receiver)
        handler.server = Mock(route="/example/v1/logs", observation=obs)
        handler.path = handler.server.route
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.send_error = Mock()
        handler.wfile = BytesIO()
        self.payload = packet(1712345678901234567, {
            "event.name": "api_request", "model": MODEL, "query_source": "sdk",
            "effort": "high", "ignored": SECRET,
        })

    def deliver(self, data, *lengths):
        self.handler.headers = Message()
        for length in lengths or [len(data)]:
            self.handler.headers["Content-Length"] = str(length)
        self.handler.rfile = BytesIO(data)
        self.handler.do_POST()

    def test_uses_only_minimum_attributes_and_never_echoes_input(self):
        self.deliver(encode(self.payload))
        self.assertEqual(self.obs.record, dict(source="api_request", vendor="Anthropic", model=MODEL,
                                              effort="high", at_ns=1712345678901234567))
        self.handler.send_response.assert_called_once_with(200)
        self.assertEqual(self.handler.wfile.getvalue(), b"{}")

    def test_unrelated_route_not_accepted(self):
        self.handler.path = "/wrong/v1/logs"
        self.deliver(encode(self.payload))
        self.handler.send_error.assert_called_once_with(404)
        self.assertIsNone(self.obs.record)

    def test_duplicate_metadata_cannot_select_one_value(self):
        row = self.payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        row["attributes"].append(dict(key="model", value=dict(stringValue="another")))
        self.deliver(encode(self.payload))
        self.handler.send_error.assert_called_once_with(400)
        self.assertTrue(self.obs.failed)

    def test_duplicate_event_invalidates_prior_report(self):
        self.deliver(encode(self.payload))
        self.deliver(encode(self.payload))
        self.assertTrue(self.obs.failed)

    def test_oversized_empty_incomplete_or_ambiguous_packets(self):
        for lengths in ((1024 * 1024 + 1,), (0,), (100,), (2, 2)):
            with self.subTest(lengths=lengths):
                self.obs.failed = False
                self.deliver(b"{}", *lengths)
                self.assertTrue(self.obs.failed)
                self.assertIsNone(self.obs.record)
