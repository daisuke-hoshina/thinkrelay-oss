"""標準入出力の相手は合成した Python プロセス。公式 CLI や認証情報は使わない。"""

from hashlib import sha256
import os
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from thinkrelay import codex_adapter as adapter
from thinkrelay.profiles import confirm_observation
from thinkrelay.validation import Hold


_FAKE = r'''
import json, sys, time

case = sys.argv[1]
def send(**msg):
    print(json.dumps(msg), flush=True)

def event(name, **params):
    send(method=name, params=params)

thread = dict(id="private-session", ephemeral=True, modelProvider="openai",
              model="example-1", reasoningEffort="high")
turn = dict(id="turn-1", status="inProgress")
limits = dict(primary=dict(usedPercent=50), secondary=dict(usedPercent=5))
sent = False
checks = 0
for line in sys.stdin:
    msg = json.loads(line)
    method, params = msg["method"], msg.get("params")
    if method == "initialized":
        continue
    if case == "hang":
        time.sleep(30)
    if case == "broken":
        print('{"id":1,"result":{},"result":"PRIVATE"}', flush=True)
        continue
    if case == "wrong_id":
        send(id=True, result={})
        continue
    if case == "error":
        send(id=msg["id"], error={"message":"PRIVATE"})
        continue
    if method == "initialize":
        result = dict(userAgent="codex/test")
        event("remoteControl/status/changed", status="enabled" if case == "remote" else "disabled")
    elif method == "account/read":
        assert params == {"refreshToken":False}
        if case == "expired":
            send(id=msg["id"], error=dict(code=401, message="PRIVATE"))
            continue
        if case == "refresh_request":
            send(id=99, method="account/chatgptAuthTokens/refresh", params=dict(reason="PRIVATE"))
            continue
        result = dict(account=dict(type="apiKey" if case == "key" else "chatgpt",
                                   planType="plus" if case == "not_pro" else "pro"))
    elif method == "account/rateLimits/read":
        checks += 1
        assert params == {}
        if case.startswith("usage-"):
            limits["primary"]["usedPercent"] = int(case.split("-")[1])
        if case == "exhausted-" + str(checks):
            limits["primary"]["usedPercent"] = 100
        if case == "notify-" + str(checks):
            event("account/rateLimits/updated", rateLimits=dict(secondary=dict(usedPercent=100)))
        if case == "sparse":
            event("account/rateLimits/updated", rateLimits=dict(credits=dict(hasCredits=True)))
        if case == "unknown" and checks == 2:
            event("account/rateLimits/updated", ordinaryUsageAllowed=None)
        if case == "changed_limit":
            event("account/rateLimits/updated", rateLimits=dict(limits, spendControlReached=True))
        result = dict(rateLimits=limits, ordinaryUsageAllowed=case != "paid" and not (sent and case == "after"))
        if case == "unknown-" + str(checks):
            result["ordinaryUsageAllowed"] = None
        if case == "conflict" and checks == 3:
            result["rateLimitsByLimitId"] = dict(codex=dict(primary=dict(usedPercent=5)))
    elif method == "model/list":
        model = dict(model="example-1", supportedReasoningEfforts=[dict(reasoningEffort="high")])
        result = dict(data=[model, model] if case == "duplicate" else [model])
    elif method == "thread/start":
        assert params["model"] == "example-1" and params["modelProvider"] == "openai"
        assert params["config"]["model_reasoning_effort"] == "high"
        assert params["ephemeral"] and params["sandbox"] == "read-only"
        assert params["approvalPolicy"] == "never" and params["cwd"] == "/job"
        result = dict(model="example-1", modelProvider="openai", reasoningEffort="high",
                      thread=thread, sandbox=dict(type="readOnly"), approvalPolicy="never",
                      serviceTier="fast" if case == "fast" else None, instructionSources=[])
        if case == "wrong_model":
            result["thread"]["model"] = "other"
        if case == "unsafe":
            result["sandbox"]["networkAccess"] = True
    elif method == "turn/start":
        assert checks == 3
        assert not sent and params == dict(threadId=thread["id"], input=[dict(type="text",text="合成")])
        sent = True
        event("skills/changed")
        if case == "skill_payload":
            event("skills/changed", extra="PRIVATE")
        if case == "warning":
            event("warning", threadId=thread["id"], message="PRIVATE")
        event("warning", threadId=thread["id"],
              message="Code Mode is unavailable because code-mode host is disabled. "
                      "Code mode will fail closed; enable `features.code_mode_host` "
                      "and install `codex-code-mode-host`.")
        send(id=msg["id"], result=dict(turn=turn))
        event("turn/started", threadId=thread["id"], turn=turn)
        if case == "disconnect":
            break
        if case == "approval":
            send(id=20, method="item/commandExecution/requestApproval", params={})
        if case == "late_limit":
            event("account/rateLimits/updated", ordinaryUsageAllowed=False)
        ids = dict(threadId="other" if case == "foreign" else thread["id"],
                   turnId="other" if case == "other_turn" else turn["id"])
        if case == "tool":
            event("item/started", **ids, item=dict(type="commandExecution"))
        event("item/completed", **ids, item=dict(type="agentMessage",phase="commentary",text="PRIVATE"))
        if case != "empty":
            text = "あ" * 21846 if case == "oversize" else "結果"
            event("item/completed", **ids, item=dict(type="agentMessage",phase="final_answer",text=text))
        turn["status"] = "failed" if case == "failed" else "completed"
        event("turn/completed", threadId=thread["id"], turn=turn)
        continue
    elif method == "thread/read":
        assert sent and params == dict(threadId=thread["id"], includeTurns=False)
        if case == "mismatch":
            thread["reasoningEffort"] = "low"
        if case == "wrong_thread":
            thread["id"] = "other"
        if case == "missing":
            thread.pop("modelProvider")
        result = dict(thread=thread)
    else:
        raise AssertionError
    send(id=msg["id"], result=result)
'''


class CodexAdapterTests(unittest.TestCase):
    def setUp(self):
        self.receive = Mock(return_value="合成")
        self.children = []

    def exchange(self, case="ok", **options):
        launch = subprocess.Popen
        self.calls = []
        send = adapter._Server.send

        def trace(server, **message):
            self.calls.append((message["method"], self.receive.call_count))
            send(server, **message)

        def fake(args, **kwargs):
            self.assertEqual(args[:4], ["/opt/codex", "app-server", "--forced-login-method", "chatgpt"])
            self.assertIn("features.shell_tool=false", args)
            self.assertIn("features.code_mode=false", args)
            self.assertIn("features.multi_agent=false", args)
            self.assertIn('web_search="disabled"', args)
            self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(kwargs["cwd"], "/job")
            self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
            kwargs.update(cwd=os.environ["HOME"], env={"LANG": "C.UTF-8", "HOME": os.environ["HOME"]})
            child = launch([sys.executable, "-BPS", "-c", _FAKE, case], **kwargs)
            self.children.append(child)
            return child

        self.receive.reset_mock()
        settings = dict(model="example-1", effort="high", run_id="run-1", receive=self.receive)
        with (patch.object(adapter.subprocess, "Popen", side_effect=fake) as popen,
              patch.object(adapter._Server, "send", trace)):
            try:
                return adapter.exchange(**(settings | options))
            finally:
                self.assertLessEqual(popen.call_count, 1)
                self.assertLessEqual(sum(name == "turn/start" for name, _ in self.calls), 1)
                self.assertTrue(all(child.returncode is not None for child in self.children))

    def test_one_turn_is_bound_to_both_observations(self):
        result = self.exchange()
        self.assertEqual(set(result), {"output", "begin_ns", "end_ns", "session_digest", "records", "tool_uses"})
        self.assertEqual(result["tool_uses"], 0)
        self.assertEqual(result["output"], "結果")
        self.assertEqual(result["session_digest"], sha256(b"private-session").hexdigest())
        self.receive.assert_called_once_with()
        observed = confirm_observation(dict(model="example-1", effort="high", vendor="OpenAI"),
                                       run_id="run-1", minimum="thread", begin_ns=result["begin_ns"],
                                       end_ns=result["end_ns"], records=result["records"])
        self.assertEqual(observed["scope"], "thread")

    def test_input_not_requested_on_preflight_failure(self):
        for case in ("broken", "error", "wrong_id", "remote", "key", "not_pro", "fast", "changed_limit",
                     "paid", "unknown", "duplicate", "unsafe", "wrong_model"):
            with self.subTest(case=case), self.assertRaises(Hold) as caught:
                self.exchange(case)
            self.receive.assert_not_called()
            self.assertNotIn("PRIVATE", str(caught.exception))
        for options in (dict(model="unsupported"), dict(effort="low"), dict(model="default")):
            with self.subTest(options=options), self.assertRaises(Hold):
                self.exchange(**options)
            self.receive.assert_not_called()

    def test_expired_or_refresh_requested_does_not_supply_tokens_retry_or_send(self):
        for case in ("expired", "refresh_request"):
            with self.subTest(case=case), self.assertRaises(Hold) as caught:
                self.exchange(case)
            self.assertNotIn("PRIVATE", str(caught.exception))
            self.receive.assert_not_called()
            self.assertEqual(self.calls, [("initialize", 0), ("initialized", 0), ("account/read", 0)])

    def test_four_checks_and_only_one_turn_when_ordinary_use_is_allowed(self):
        read = "account/rateLimits/read"
        for case in ("usage-0", "usage-74", "usage-75", "usage-99", "sparse"):
            with self.subTest(case=case):
                self.assertEqual(self.exchange(case)["output"], "結果")
                self.assertEqual(self.calls, [
                    ("initialize", 0), ("initialized", 0), ("account/read", 0), (read, 0),
                    ("model/list", 0), ("thread/start", 0), (read, 0), (read, 1),
                    ("turn/start", 1), ("thread/read", 1), (read, 1)])
                self.receive.assert_called_once_with()

    def test_limit_or_uncertainty_at_each_stage_stops_without_retry(self):
        for signal, reason in (("exhausted", "codex_limit_reached"),
                               ("notify", "codex_limit_reached"), ("unknown", "cost_unverified")):
            for n in range(1, 5):
                with self.subTest(signal=signal, check=n):
                    with self.assertRaises(Hold) as caught:
                        self.exchange(f"{signal}-{n}")
                    self.assertEqual(caught.exception.args, (reason, "codex"))
                    self.assertEqual(self.receive.call_count, int(n >= 3))
                    methods = [method for method, _ in self.calls]
                    self.assertEqual(methods.count("account/rateLimits/read"), n)
                    self.assertEqual(methods.count("turn/start"), int(n == 4))
        with self.assertRaisesRegex(Hold, "cost_unverified"):
            self.exchange("conflict")
        self.receive.assert_called_once_with()
        self.assertNotIn(("turn/start", 1), self.calls)

    def test_credits_are_neither_required_nor_permission_to_exceed_limits(self):
        for credits in (None, {}, dict(hasCredits=False, balance="0"),
                        dict(hasCredits=True, balance="123"), dict(unlimited=True)):
            limits = dict(primary=dict(usedPercent=99), secondary=dict(usedPercent=99),
                          credits=credits)
            reply = dict(rateLimits=limits, ordinaryUsageAllowed=True)
            adapter._limits(reply)
            for flag in (False, None, 1, "true"):
                with self.assertRaisesRegex(Hold, "cost_unverified"):
                    adapter._limits(dict(reply, ordinaryUsageAllowed=flag))
            with self.assertRaisesRegex(Hold, "cost_unverified"):
                adapter._limits(dict(rateLimits=limits))
            with self.assertRaisesRegex(Hold, "cost_unverified"):
                adapter._limits(dict(reply, spendControlReached=True))
            with self.assertRaisesRegex(Hold, "codex_limit_reached"):
                adapter._limits(dict(reply, rateLimits=dict(limits, secondary=dict(usedPercent=100))))

    def test_window_shape_and_sparse_updates(self):
        reply = dict(ordinaryUsageAllowed=True)
        for limits in (None, {}, dict(primary=None), dict(primary={}), dict(primary=5),
                       *(dict(primary=dict(usedPercent=v)) for v in (True, -1, None, 1.0, "1"))):
            with self.subTest(limits=limits), self.assertRaisesRegex(Hold, "cost_unverified"):
                adapter._limits(dict(reply, rateLimits=limits))
        adapter._limits(dict(reply, rateLimits=dict(primary=dict(usedPercent=0), secondary=None)))
        adapter._limits({}, update=True)
        adapter._limits(dict(rateLimits=dict(secondary=dict(usedPercent=75))), update=True)
        for changes in (dict(ordinaryUsageAllowed=None), dict(spendControlReached=True),
                        dict(ordinaryUsageAllowed=False)):
            with self.assertRaisesRegex(Hold, "cost_unverified"):
                adapter._limits(dict(rateLimits=changes), update=True)
        with self.assertRaisesRegex(Hold, "codex_limit_reached"):
            adapter._limits(dict(rateLimitReachedType="PRIVATE"), update=True)

    def test_only_the_selected_quota_must_agree(self):
        for key in ("codex", "selected"):
            limits = dict(primary=dict(usedPercent=75))
            if key != "codex":
                limits["limitId"] = key
            reply = dict(ordinaryUsageAllowed=True, rateLimits=limits)
            other = "codex" if key != "codex" else "unrelated"
            indexed = {other: dict(primary=dict(usedPercent=100), spendControlReached=True)}
            adapter._limits(dict(reply, rateLimitsByLimitId=indexed))
            indexed[key] = dict(limits)
            adapter._limits(dict(reply, rateLimitsByLimitId=indexed))
            for value in (dict(secondary=dict(usedPercent=100)), dict(spendControlReached=True),
                          dict(rateLimitReachedType="PRIVATE"), dict(ordinaryUsageAllowed=False),
                          dict(limitId=other), dict(primary=dict(usedPercent=76)), None):
                indexed[key] = value
                with self.subTest(key=key, value=value), self.assertRaises(Hold) as caught:
                    adapter._limits(dict(reply, rateLimitsByLimitId=indexed))
                self.assertNotIn("PRIVATE", str(caught.exception))

    def test_contradictory_plan_in_quota_or_update(self):
        limits = dict(primary=dict(usedPercent=3), planType="other")
        for update in (True, False):
            with self.assertRaisesRegex(Hold, "unverified_account"):
                adapter._limits(dict(ordinaryUsageAllowed=True, rateLimits=limits), update=update)

    def test_incomplete_or_unbound_turn_never_retried(self):
        for case in ("warning", "skill_payload", "foreign", "other_turn", "approval", "tool", "missing", "wrong_thread",
                     "mismatch", "failed", "empty", "oversize", "disconnect", "late_limit", "after"):
            with self.subTest(case=case), self.assertRaises(Hold):
                self.exchange(case)
            self.receive.assert_called_once_with()

    def test_probe_aborts_and_reaps_child(self):
        for signal in (RuntimeError("probe"), InterruptedError("probe"), ValueError("probe")):
            self.receive.side_effect = signal
            with self.subTest(signal=signal), self.assertRaises(type(signal)) as caught:
                self.exchange()
            self.assertIs(caught.exception, signal)
            self.receive.assert_called_once_with()

    def test_unresponsive_server(self):
        with patch.object(adapter, "_TIMEOUT", 0.1), self.assertRaisesRegex(Hold, "codex_timeout"):
            self.exchange("hang")
        self.receive.assert_not_called()
