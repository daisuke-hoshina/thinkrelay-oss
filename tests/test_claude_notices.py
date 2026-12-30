"""Replay synthetic stream-json frames in memory. No CLI, network or accounts."""

import json
import unittest

import test_adapter
import test_claude_adapter as fixture
from thinkrelay import adapter
from thinkrelay.claude_failure import ClaudeFailure, decode
from thinkrelay.validation import Hold


STATUS = dict(type="system", subtype="status", status=None,
              uuid="11111111-2222-4333-8444-555555555555")
RUNNING = dict(type="system", subtype="session_state_changed", state="running",
               uuid="22222222-2222-4333-8444-555555555555")
IDLE = dict(RUNNING, state="idle")


class Stream(unittest.TestCase):
    def replay(self, edit, *, opus=True, reason="claude_protocol", check=None, stage="response"):
        case = fixture.AdapterTests()
        try:
            case.setUp()
            if opus:
                case.use_opus("high")
            edit(case.script)
            model = fixture.OPUS if opus else fixture.MODEL
            if check is None:
                return case.call(model=model)
            with self.assertRaises(ClaudeFailure) as caught:
                case.call(model=model)
            failure = caught.exception
            self.assertEqual((failure.args[0], failure.stage, failure.check), (reason, stage, check))
            record = failure.record()
            self.assertNotIn(fixture.SECRET, json.dumps(record))
            self.assertLess(len(fixture.encode(record)), 256)
            self.assertEqual(decode(record, child=True).record(), record)
            state = failure.diagnostic()
            self.assertFalse(state["retry"] or state["resume_authorized"] or state["launch_authorized"])
            self.assertEqual(state["remote_delivery"], "unknown")
        finally:
            case.doCleanups()
            self.assertEqual([sent["type"] for sent in case.script.sent], ["control_request", "user"])

    def test_status_before_and_after_init_is_inert_for_both_models(self):
        def edit(s):
            s.events = [STATUS, s.initial, STATUS, STATUS, s.assistant, s.result]

        for opus in (True, False):
            with self.subTest(opus=opus):
                reply = self.replay(edit, opus=opus)
                self.assertEqual(reply["output"], "回答")
                self.assertEqual(reply["claude_notices"], ["after_init_status", "before_init_status"])
                self.assertEqual(len(reply["records"]), 1)
                self.assertNotIn(STATUS["uuid"], repr(reply))

    def test_running_and_idle_never_substitute_for_result(self):
        def edit(s):
            s.events = [RUNNING, s.initial, RUNNING, s.assistant, IDLE, s.result, IDLE]

        self.assertEqual(self.replay(edit)["claude_notices"], [
            "after_init_idle", "after_init_running", "after_result_idle", "before_init_running"])
        self.replay(lambda s: s.events.__setitem__(-1, IDLE),
                    check="event", reason="claude_incomplete")

    def test_the_three_dev9_init_failures_are_distinct(self):
        unknown = dict(type="system", subtype=fixture.SECRET, data=fixture.SECRET)
        self.replay(lambda s: s.events.insert(1, dict(s.initial)), check="duplicate_init")
        self.replay(lambda s: s.events.insert(0, unknown), check="before_init_unknown")
        self.replay(lambda s: s.events.insert(1, unknown), check="after_init_unknown")

    def test_missing_and_invalid_init_cannot_be_replaced_by_status(self):
        self.replay(lambda s: s.events.__setitem__(0, STATUS), check="missing_init")
        for key, check in (("tools", "tools"), ("mcp_servers", "mcp"), ("model", "model")):
            def edit(s):
                s.events.insert(0, STATUS)
                del s.initial[key]
            self.replay(edit, check=check)

    def test_non_passive_events_keep_order_but_never_payload(self):
        cases = [
            (dict(STATUS, status="compacting"), "compact"),
            (dict(STATUS, compact_result="success"), "compact"),
            (dict(STATUS, compact_error=fixture.SECRET), "compact"),
            (dict(STATUS, permissionMode="bypassPermissions"), "permission"),
            (dict(STATUS, error=fixture.SECRET), "invalid_status"),
            (dict(STATUS, uuid=fixture.SECRET), "invalid_status"),
            (dict(STATUS, status=False), "invalid_status"),
            (dict(type="system", subtype="status", uuid=STATUS["uuid"]), "invalid_status"),
            (dict(type="system", subtype="status", status=None), "invalid_status"),
            (dict(RUNNING, state="requires_action"), "action"),
            (dict(RUNNING, state=fixture.SECRET), "invalid_state"),
            (dict(RUNNING, tool_use_id=fixture.SECRET), "invalid_state"),
            (IDLE, "invalid_state"),
            (dict(type="system", subtype="informational", level="warning"), "warning"),
            (dict(type="system", subtype="informational", content=fixture.SECRET), "banner"),
            (dict(type="system", subtype="hook_response"), "hook"),
            (dict(type="system", subtype="model_refusal_fallback"), "fallback"),
            (dict(type="system", subtype="api_retry"), "api_retry"),
            (dict(type="system", subtype=[fixture.SECRET]), "malformed"),
            (dict(type="system"), "malformed"),
        ]
        for event, category in cases:
            for index, prefix in enumerate(("before_init_", "after_init_")):
                with self.subTest(category=category, position=index):
                    self.replay(lambda s: s.events.insert(index, event), check=prefix + category)

    def test_session_and_parent_are_not_optional_for_status(self):
        for updates in (dict(session_id=None), dict(session_id=fixture.SECRET),
                        dict(parent_tool_use_id=fixture.SECRET)):
            self.replay(lambda s: s.events.insert(1, dict(STATUS, **updates)), check="session")

    def test_retry_records_only_bounded_error_and_http_evidence(self):
        cases = [
            (401, "authentication_failed", "http_401_authentication_failed"),
            (403, "oauth_org_not_allowed", "http_403_oauth_org_not_allowed"),
            (429, "rate_limit", "http_429_rate_limit"),
            (529, "overloaded", "http_529_overloaded"),
            (503, "server_error", "http_503_server_error"),
            (None, "unknown", "no_http_unknown"),
            (418, fixture.SECRET, "other_http_unclassified"),
            (True, "rate_limit", "unverified_rate_limit"),
            ("429", [fixture.SECRET], "unverified_unclassified"),
            (429.0, "unknown", "unverified_unknown"),
            (999999, {}, "unverified_unclassified"),
        ]
        for status, error, suffix in cases:
            event = dict(type="system", subtype="api_retry", error_status=status, error=error,
                         uuid=fixture.SECRET, message=fixture.SECRET, attempt=1, retry_delay_ms=1,
                         usage_limit={"rate_limit_type": fixture.SECRET})
            for index, prefix in enumerate(("before_init_", "after_init_")):
                with self.subTest(suffix=suffix, index=index):
                    self.replay(lambda s: s.events.insert(index, event),
                                check=prefix + "api_retry_" + suffix)

    def test_retry_does_not_infer_a_missing_response_or_cause(self):
        retry = dict(type="system", subtype="api_retry")
        for extra, label in (({}, "api_retry"),
                             (dict(error="rate_limit"), "api_retry_unverified_rate_limit"),
                             (dict(error_status=429), "api_retry_http_429_unclassified"),
                             (dict(error_status=None), "api_retry_no_http_unclassified")):
            self.replay(lambda s: s.events.insert(1, retry | extra), check="after_init_" + label)
        self.replay(lambda s: s.events.insert(1, dict(retry, session_id=fixture.SECRET,
                                                      error_status=529, error="overloaded")),
                    check="session")

    def test_only_same_session_idle_can_follow_result(self):
        for event in (STATUS, RUNNING, dict(IDLE, session_id=fixture.SECRET),
                      dict(IDLE, parent_tool_use_id=fixture.SECRET), dict(IDLE, error=True),
                      dict(type="result"), dict(type="system", subtype=fixture.SECRET)):
            self.replay(lambda s: s.events.extend([IDLE, event]), stage="exit", check="trailing_event")

    def test_notices_do_not_relax_quota_or_observation(self):
        def quota(s):
            s.events[1:1] = [STATUS, dict(type="rate_limit_event", rate_limit_info=dict(
                status="rejected", isUsingOverage=False))]

        def missing(s):
            s.events.insert(1, STATUS)
            s.facts.clear()

        self.replay(quota, reason="claude_limit_reached", check="event")
        self.replay(missing, reason="claude_missing_observation", stage="observation", check="observation")


class NoticeReceipt(test_adapter.Prepared):
    def test_categories_survive_verification_without_raw_frames(self):
        self.opus_configuration()

        def reply(item, prompt, check, authorize):
            authorize()
            case = fixture.AdapterTests()
            try:
                case.setUp()
                case.use_opus("high")
                case.script.events.insert(0, STATUS)
                case.script.events.append(IDLE)
                return case.call(model=fixture.OPUS, run_id=item["run_id"])
            finally:
                case.doCleanups()

        state = self.call(reply)
        self.assertEqual(state["status"], "verified")
        self.assertEqual(state["claude_notices"], ["after_result_idle", "before_init_status"])
        self.assertEqual(state, adapter.status(self.root, "one"))
        path = self.root / ".thinkrelay/sessions/run-one/proof"
        self.assertNotIn(STATUS["uuid"], path.read_text())
        original = json.loads(path.read_bytes())
        for bad in (None, [], [fixture.SECRET], [[]], ["before_init_status"] * 2,
                    ["before_init_status", "after_result_idle"]):
            path.write_text(json.dumps(dict(original, claude_notices=bad)))
            with self.assertRaises(Hold):
                adapter.status(self.root, "one")

    def test_other_adapter_cannot_attach_claude_categories(self):
        def wrong(*args):
            return dict(self.reply(*args), claude_notices=["after_init_idle"])

        with self.assertRaisesRegex(Hold, "invalid_artifact"):
            self.call(wrong)
        self.assertEqual(adapter.status(self.root, "one")["status"], "unknown")
