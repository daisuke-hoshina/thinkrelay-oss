"""隔離済みの環境で公式 Codex app-server と一時スレッドの 1 ターンだけを交換する。"""

from contextlib import contextmanager
from hashlib import sha256
import json
import math
import os
import select
import subprocess
import time

from .profiles import _valid_label, confirm_observation
from .validation import Hold, identifier


_ENV = {"HOME": "/home/lab", "CODEX_HOME": "/home/lab/.codex",
        "PATH": "/opt:/usr/bin:/bin", "LANG": "C.UTF-8", "TERM": "dumb"}
_CONFIG = (
    "analytics.enabled=false", "check_for_update_on_startup=false",
    'web_search="disabled"', 'sandbox_mode="read-only"', 'approval_policy="never"',
    'history.persistence="none"', "mcp_servers={}", "features.shell_tool=false",
    "features.multi_agent=false", "features.apps=false", "features.hooks=false",
    "features.memories=false", "features.image_generation=false",
    "features.code_mode=false", "features.code_mode_host=false",
)
_TIMEOUT = 150
_MAX_LINE = 2 * 1024 * 1024
_MAX_STREAM = 16 * 1024 * 1024


def _require(condition, reason="invalid_response"):
    if not condition:
        raise Hold(reason, "codex")


def _object(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _number(value):
    number = float(value)
    _require(math.isfinite(number))
    return number


def _text(value):
    _require(type(value) is str and value.strip() and "\x00" not in value
             and len(value.encode("utf-8")) <= 65536, "invalid_text")
    return value


def _server_args():
    args = ["/opt/codex", "app-server", "--forced-login-method", "chatgpt"]
    for entry in _CONFIG:
        args.extend(("-c", entry))
    return args


@contextmanager
def _client():
    child = subprocess.Popen(_server_args(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, bufsize=0, cwd="/job", env=_ENV.copy())
    try:
        yield _Server(child)
    finally:
        child.stdin.close()
        child.stdout.close()
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            child.terminate()
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


class _Server:
    """改行区切りの JSON-RPC。途中で応答が途絶えても送信し直さない。"""

    def __init__(self, child):
        self.process = child
        self.reader, self.writer = child.stdout.fileno(), child.stdin.fileno()
        os.set_blocking(self.reader, False)
        os.set_blocking(self.writer, False)
        self._setup_rpc(_TIMEOUT)

    def _setup_rpc(self, timeout):
        self.deadline = time.monotonic() + timeout
        self.buffer = bytearray()
        self.received = self.sequence = 0
        self.thread = None
        self.turn = None
        self.answer = None
        self.complete = False
        self.tool_uses = 0

    def _wait(self, reading):
        left = self.deadline - time.monotonic()
        _require(left > 0, "codex_timeout")
        r, w, _ = select.select([self.reader] if reading else [],
                                [] if reading else [self.writer], [], left)
        _require(r or w, "codex_timeout")

    def send(self, **message):
        data = memoryview((json.dumps(dict(jsonrpc="2.0", **message), ensure_ascii=False) + "\n").encode())
        while data:
            self._wait(False)
            data = data[os.write(self.writer, data):]

    def read(self):
        while (end := self.buffer.find(b"\n")) < 0:
            _require(len(self.buffer) <= _MAX_LINE, "response_too_large")
            self._wait(True)
            block = os.read(self.reader, 65536)
            _require(block, "codex_disconnected")
            self.received += len(block)
            _require(self.received <= _MAX_STREAM, "response_too_large")
            self.buffer.extend(block)
        _require(end <= _MAX_LINE, "response_too_large")
        line = self.buffer[:end].decode("utf-8")
        del self.buffer[:end + 1]
        return self._decode(line)

    @staticmethod
    def _decode(line):
        msg = json.loads(line, object_pairs_hook=_object, parse_constant=_number, parse_float=_number)
        _require(type(msg) is dict and msg.get("jsonrpc", "2.0") == "2.0")
        return msg

    def call(self, method, **params):
        self.sequence += 1
        self.send(id=self.sequence, method=method, params=params)
        while True:
            msg = self.read()
            if "id" in msg:
                _require(type(msg["id"]) is int and msg["id"] == self.sequence
                         and "method" not in msg and "error" not in msg and type(msg.get("result")) is dict,
                         "rpc_refused")
                return msg["result"]
            self.event(msg, pending=method == "turn/start")

    def _bind_turn(self, value):
        _require(identifier(value) and (self.turn is None or self.turn == value), "wrong_turn")
        self.turn = value

    def _observe_item(self, item):
        if item["type"] not in ("userMessage", "reasoning", "agentMessage"):
            self.tool_uses += 1
            raise Hold("tool_attempt", "codex")

    def event(self, msg, *, pending=False):
        method, params = msg.get("method"), msg.get("params")
        _require("id" not in msg and "result" not in msg and "error" not in msg
                 and type(method) is str and type(params) is dict)
        if method == "thread/started":
            key = params["thread"]["id"]
            _require(identifier(key) and (self.thread is None or self.thread == key), "wrong_thread")
            self.thread = key
            return
        if "threadId" in params:
            _require(params["threadId"] == self.thread, "wrong_thread")
        if method == "remoteControl/status/changed":
            _require(params.get("status") == "disabled", "remote_control_unverified")
            return
        if method == "skills/changed":
            # The isolated server invalidates its skill list even while idle.
            # We never load that list or grant access to a skill.
            _require(params == {}, "unexpected_event")
            return
        if method == "account/rateLimits/updated":
            _limits(params, update=True)
            return
        if method == "account/updated":
            _require(params["authMode"] == "chatgpt" and params.get("planType") == "pro",
                     "unverified_account")
            return
        if method == "warning":
            # 0.180.0 reports the deliberately disabled tool host before turn/start.
            disabled = ("Code Mode is unavailable because code-mode host is disabled. "
                        "Code mode will fail closed; enable `features.code_mode_host` "
                        "and install `codex-code-mode-host`.")
            _require(self.thread is not None and params == {"threadId": self.thread,
                                                           "message": disabled}, "codex_warning")
            return
        if method in ("thread/status/changed", "thread/tokenUsage/updated",
                      "thread/name/updated", "configWarning", "deprecationNotice"):
            return
        _require((pending or self.turn is not None) and not self.complete
                 and params.get("threadId") == self.thread, "unexpected_event")
        if method in ("turn/started", "turn/completed"):
            turn = params["turn"]
            self._bind_turn(turn["id"])
            _require(turn.get("error") is None, "turn_failed")
            if method == "turn/completed":
                _require(turn["status"] == "completed" and self.answer is not None, "turn_failed")
                for item in turn.get("items", []):
                    self._observe_item(item)
                self.complete = True
            else:
                _require(turn.get("status") == "inProgress", "turn_failed")
            return
        self._bind_turn(params.get("turnId"))
        if method in ("item/started", "item/completed"):
            item = params["item"]
            self._observe_item(item)
            if method == "item/completed" and item["type"] == "agentMessage":
                if item.get("phase") != "commentary":
                    _require(item.get("phase") in (None, "final_answer") and self.answer is None)
                    self.answer = _text(item["text"])
        else:
            _require(method in ("item/agentMessage/delta", "item/reasoning/summaryTextDelta",
                                "item/reasoning/summaryPartAdded", "item/reasoning/textDelta"),
                     "unexpected_event")

    def drain(self):
        # 応答の直後や親からの入力待ち中に届いた枠外通知も起動前に照合する。
        while self.buffer or select.select([self.reader], [], [], 0)[0]:
            self.event(self.read())

    def run(self, prompt):
        result = self.call("turn/start", threadId=self.thread, input=[{"type": "text", "text": prompt}])
        self._bind_turn(result["turn"]["id"])
        _require(result["turn"].get("status", "inProgress") == "inProgress"
                 and result["turn"].get("error") is None, "turn_failed")
        while not self.complete:
            self.event(self.read())
        return self.answer


def _usage(limits):
    values = {}
    for name in ("primary", "secondary"):
        window = limits.get(name)
        if window is None:
            continue
        _require(type(window) is dict, "cost_unverified")
        used = window.get("usedPercent")
        _require(type(used) is int and used >= 0, "cost_unverified")
        _require(used < 100, "codex_limit_reached")
        values[name] = used
    return values


def _limits(reply, *, update=False):
    """通常枠の明示許可を毎回照合する。残高やクレジットは許可の根拠にしない。"""
    _require(type(reply) is dict, "cost_unverified")
    limits = reply.get("rateLimits", {})
    indexed = reply.get("rateLimitsByLimitId")
    _require(type(limits) is dict and (indexed is None or type(indexed) is dict), "cost_unverified")
    key = limits.get("limitId")
    if key is None:
        key = "codex"
    _require(type(key) is str and key.strip(), "cost_unverified")
    same = indexed.get(key, {}) if indexed else {}
    _require(type(same) is dict and same.get("limitId") in (None, key), "cost_unverified")
    # 併記された同じ枠だけを照合し、他の枠への切り替えは行わない。
    for source in (reply, limits, same):
        _require(source.get("planType") in (None, "pro"), "unverified_account")
        _require(source.get("rateLimitReachedType") is None, "codex_limit_reached")
    usage, duplicate = _usage(limits), _usage(same)
    _require(all(usage[k] == duplicate[k] for k in usage.keys() & duplicate.keys()), "cost_unverified")
    # 更新通知は変更された項目だけのことがある。明示的な null は不明扱い。
    if not update:
        _require("primary" in usage and reply.get("ordinaryUsageAllowed") is True, "cost_unverified")
    for source in (reply, limits, same):
        spend = source.get("spendControlReached")
        _require(source.get("ordinaryUsageAllowed", True) is True
                 and (spend is None or spend is False), "cost_unverified")


def _refresh_limits(server):
    _limits(server.call("account/rateLimits/read"))
    server.drain()


def _preflight(server, model, effort):
    server.call("initialize", clientInfo=dict(name="thinkrelay", version="0.5.0"))
    server.send(method="initialized")
    account = server.call("account/read", refreshToken=False)["account"]
    _require(account["type"] == "chatgpt" and account["planType"] == "pro", "unverified_account")
    _refresh_limits(server)
    catalog = server.call("model/list")["data"]
    choices = [entry for entry in catalog if entry["model"] == model]
    _require(len(choices) == 1 and not choices[0].get("hidden")
             and any(x["reasoningEffort"] == effort for x in choices[0]["supportedReasoningEfforts"]),
             "unsupported_profile")
    start = server.call("thread/start", cwd="/job", modelProvider="openai", model=model,
                        approvalPolicy="never", sandbox="read-only", ephemeral=True,
                        config=dict(model_reasoning_effort=effort))
    _require(start["approvalPolicy"] == "never" and start["sandbox"]["type"] == "readOnly"
             and not start["sandbox"].get("networkAccess") and not start.get("instructionSources")
             and start.get("serviceTier") is None and start.get("cwd", "/job") == "/job"
             and start["modelProvider"] == "openai" and start["model"] == model
             and start["reasoningEffort"] == effort, "unsafe_thread")
    thread = start["thread"]
    _require(thread["ephemeral"] is True and not thread.get("forkedFromId") and not thread.get("turns")
             and identifier(thread["id"]) and server.thread in (None, thread["id"]), "unsafe_thread")
    server.thread = thread["id"]
    return thread


def _observe(thread, server, run_id, model, effort, source):
    _require(thread["id"] == server.thread and thread["modelProvider"] == "openai"
             and thread["model"] == model and thread["reasoningEffort"] == effort,
             "unconfirmed_profile")
    return dict(run_id=run_id, source=source, at_ns=time.time_ns(), vendor="OpenAI",
                model=thread["model"], effort=thread["reasoningEffort"])


def exchange(*, model: str, effort: str, run_id: str, receive) -> dict:
    """親が隔離、実行権、停止と総期限を管理する。観測はスレッド単位に限る。"""
    _require(_valid_label(model) and model != "default" and effort in ("low", "medium", "high", "xhigh", "max")
             and identifier(run_id) and run_id != "unknown" and callable(receive), "invalid_request")
    receiving = False
    failure = "codex_preflight_unverified"
    try:
        with _client() as server:
            start = _preflight(server, model, effort)
            first = _observe(start, server, run_id, model, effort, "thread/start")
            server.drain()
            # スレッド準備中に枠が尽きていたら、親に入力を求めない。
            _refresh_limits(server)
            # 親による事前検査だけの中断も含め、コールバックの例外は変換しない。
            receiving = True
            prompt = receive()
            receiving = False
            failure = "codex_input_unverified"
            prompt = _text(prompt)
            server.drain()
            # 親の承認と入力を待つ間にも枠が変わりうる。ここでも失敗時は再送しない。
            _refresh_limits(server)
            begin = time.time_ns()
            failure = "codex_turn_unverified"
            output = server.run(prompt)
            end = time.time_ns()
            failure = "codex_profile_unverified"
            after = server.call("thread/read", threadId=server.thread, includeTurns=False)["thread"]
            last = _observe(after, server, run_id, model, effort, "thread/read")
            failure = "codex_limits_unverified"
            _refresh_limits(server)
            records = [first, last]
            confirm_observation(dict(vendor="OpenAI", model=model, effort=effort), run_id=run_id,
                                begin_ns=begin, end_ns=end, records=records, minimum="thread")
            return dict(output=output, session_digest=sha256(server.thread.encode()).hexdigest(),
                        begin_ns=begin, end_ns=end, records=records, tool_uses=server.tool_uses)
    except (OSError, KeyError, TypeError, AttributeError, ValueError, OverflowError, RecursionError):
        if receiving:
            raise
    raise Hold(failure, "codex")
