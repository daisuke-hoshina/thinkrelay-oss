"""隔離済みの Claude Code と 1 回だけ通信し、同じ実行の観測を照合する。"""

from contextlib import contextmanager
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler
import json
import os
import re
import secrets
from select import select
from socketserver import TCPServer
import subprocess
from threading import Thread
import time
import uuid

from .claude_failure import ClaudeFailure, system_check
from .profiles import confirm_observation
from .validation import Hold, identifier


# Pinned CLI capabilities, not account entitlements. Never send an alias as --model.
MODELS = {
    "claude-opus-5-6": ("opus", ("low", "medium", "high", "xhigh", "max")),
    "claude-sonnet-5-6": ("sonnet", ("low", "medium", "high", "xhigh", "max")),
}


def _require(ok, reason="claude_protocol", *, check=None):
    if not ok:
        error = Hold(reason, "claude")
        error.protocol_check = check
        raise error


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _invalid(value):
    raise ValueError


def _decode(data):
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid)
    _require(isinstance(obj, dict))
    return obj


def _attributes(entries):
    return _unique([(item["key"], item["value"].get("stringValue")) for item in entries])


class _Observation:
    """起動ごとに異なる経路で受け取り、必要な項目以外は残さない。"""

    def __init__(self, session):
        self.session = session
        self.failed = False
        self.record = None

    def ingest(self, data):
        for batch in _decode(data)["resourceLogs"]:
            resource = _attributes(batch.get("resource", {}).get("attributes", []))
            for scope in batch["scopeLogs"]:
                for event in scope["logRecords"]:
                    facts = _attributes(event.get("attributes", []))
                    name = facts.get("event.name")
                    if name == "api_error":
                        self.failed = True
                    if name != "api_request":
                        continue
                    stamp = event["timeUnixNano"]
                    _require(self.record is None and facts["query_source"] == "sdk")
                    _require(re.fullmatch("[0-9]{19}", str(stamp)))
                    for source in (resource, facts):
                        for key in ("session.id", "session_id"):
                            _require(source.get(key, self.session) == self.session)
                    self.record = dict(at_ns=int(stamp), source=name, vendor="Anthropic",
                                       model=facts["model"], effort=facts["effort"])


class _Receiver(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if not hmac.compare_digest(self.path, self.server.route):
            self.send_error(404)
            return
        try:
            lengths = self.headers.get_all("Content-Length")
            _require(len(lengths) == 1 and not self.headers.get_all("Transfer-Encoding"))
            size = int(lengths[0])
            _require(0 < size <= 1024 * 1024)
            payload = self.rfile.read(size)
            _require(len(payload) == size)
            self.server.observation.ingest(payload)
        except Exception:
            self.server.observation.failed = True
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


class _Loopback(TCPServer):
    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(1)
        return sock, addr

    def handle_error(self, request, client_address):
        self.observation.failed = True


@contextmanager
def _collect(observation):
    prefix = "/" + secrets.token_hex(32)
    with _Loopback(("127.0.0.1", 0), _Receiver) as server:
        server.route = prefix + "/v1/logs"
        server.observation = observation
        worker = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}{prefix}"
        finally:
            server.shutdown()
            worker.join()


# 呼び出し元の API キー、プロキシ、代替プロバイダ、計測設定等は継承しない。
_ENV = dict(
    HOME="/home/lab", PATH="/opt:/usr/bin:/bin", LANG="C.UTF-8", CLAUDE_CONFIG_DIR="/home/lab/.claude",
    TERM="dumb", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", CLAUDE_CODE_IDE_SKIP_AUTO_INSTALL="1",
    DISABLE_AUTOUPDATER="1", DISABLE_ERROR_REPORTING="1", DISABLE_NON_ESSENTIAL_MODEL_CALLS="1",
    CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1", CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
    CLAUDE_CODE_DISABLE_CRON="1", CLAUDE_CODE_MAX_RETRIES="0",
)
_BASE = ["/opt/claude", "--setting-sources", "", "--settings",
         json.dumps(dict(disableAllHooks=True, autoMemoryEnabled=False, fastMode=False))]


def _wait(deadline, *, read=(), write=()):
    remaining = deadline - time.monotonic()
    _require(remaining > 0, "claude_timeout")
    ready, writable, _ = select(read, write, (), remaining)
    _require(ready or writable, "claude_timeout")


def _send(proc, message):
    data = memoryview((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
    deadline = time.monotonic() + 10
    while data:
        _wait(deadline, write=[proc.stdin])
        count = os.write(proc.stdin.fileno(), data)
        _require(count > 0)
        data = data[count:]


def _chunks(proc, timeout):
    deadline = time.monotonic() + timeout
    remaining = 2 * 1024 * 1024
    while True:
        _wait(deadline, read=[proc.stdout])
        block = os.read(proc.stdout.fileno(), 65536)
        if not block:
            return
        remaining -= len(block)
        _require(remaining >= 0)
        yield block


def _events(proc, pending):
    for block in _chunks(proc, 150):
        pending.extend(block)
        while (end := pending.find(b"\n")) >= 0:
            event = _decode(pending[:end])
            del pending[:end + 1]
            yield event
    _require(not pending)


@contextmanager
def _client(args, env):
    proc = subprocess.Popen(_BASE + args, env=env, cwd="/job", bufsize=0,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        os.set_blocking(proc.stdin.fileno(), False)
        yield proc
    finally:
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        finally:
            proc.stdin.close()
            proc.stdout.close()


def _authenticate(organization):
    with _client(["auth", "status", "--json"], _ENV) as proc:
        proc.stdin.close()
        status = _decode(b"".join(_chunks(proc, 15)))
        _require(proc.wait(timeout=5) == 0 and status.get("loggedIn") is True
                 and status.get("authMethod") == "claude.ai" and status.get("apiProvider") == "firstParty"
                 and status.get("apiKeySource") in (None, "none")
                 and status.get("subscriptionType") in ("max", "pro"), "claude_auth_unverified")
        _require(status.get("hasExtraUsageEnabled", False) is False, "claude_cost_unverified")
        stored = status.get("storedLoginOrganizationUuid")
        _require(status.get("storedClaudeAiLogin") is True and isinstance(stored, str) and stored
                 and status.get("orgId") in (None, stored)
                 and hashlib.sha256(stored.encode()).hexdigest() == organization,
                 "claude_organization_unverified")
        return status["subscriptionType"]


def _quota(event):
    quota = event.get("rate_limit_info")
    _require(type(quota) is dict, "claude_cost_unverified")
    _require(quota.get("status") != "rejected", "claude_limit_reached")
    _require(quota.get("status") in ("allowed", "allowed_warning")
             and quota.get("isUsingOverage") is False, "claude_cost_unverified")


def _notice(event, session):
    _require(event.get("session_id") in (None, session) and event.get("parent_tool_use_id") is None,
             check="session")
    if event.get("type") == "rate_limit_event":
        _quota(event)
    else:
        _require(event.get("type") == "system" and event.get("subtype") == "ui_invalidate",
                 check="notice")


def _drain(proc, events, pending, session):
    # Process notices queued with the handshake or while waiting for the parent.
    while pending or select([proc.stdout], [], [], 0)[0]:
        _notice(next(events), session)


def _initialize(proc, events, model, effort, session, plan):
    request_id = str(uuid.uuid4())
    _send(proc, dict(type="control_request", request_id=request_id, request=dict(subtype="initialize")))
    message = next(events)
    while message.get("type") != "control_response":
        _notice(message, session)
        message = next(events)
    _require(message["type"] == "control_response" and message.get("session_id") in (None, session))
    reply = message["response"]
    _require(reply["subtype"] == "success" and reply["request_id"] == request_id)
    metadata = reply["response"]
    if "account" in metadata:
        account = metadata["account"]
        _require(account.get("hasExtraUsageEnabled", False) is False, "claude_cost_unverified")
        _require(account.get("apiProvider") == "firstParty"
                 and account.get("subscriptionType") in (plan, "Claude " + plan.title())
                 and account.get("apiKeySource") in (None, "none"), "claude_auth_unverified")
    alias, _ = MODELS[model]
    catalog = metadata.get("models")
    _require(isinstance(catalog, list) and all(isinstance(m, dict) for m in catalog),
             "claude_model_unverified")
    # "default" may resolve to the same model. It is never evidence for the chosen family.
    models = [entry for entry in catalog if entry.get("value") == alias]
    _require(len(models) == 1 and models[0].get("resolvedModel") == model,
             "claude_model_unverified")
    levels = models[0].get("supportedEffortLevels")
    _require(models[0].get("supportsEffort") is True and isinstance(levels, list)
             and all(isinstance(level, str) for level in levels) and effort in levels,
             "claude_effort_unverified")
    _require(proc.poll() is None)


def _text(value):
    if type(value) is not str or len(value) > 65536 or not value.strip() or "\0" in value:
        return False
    try:
        return len(value.encode("utf-8")) <= 65536
    except UnicodeEncodeError:
        return False


def _passive(event, session):
    """Only inert SDKStatusMessage / SDKSessionStateChangedMessage shapes.

    Permission changes, compaction, requests for input and additional fields
    are not benign status updates. Never read or log a banner's text.
    """
    if (event.get("type") != "system" or event.get("session_id") != session
            or event.get("parent_tool_use_id") is not None):
        return None
    extra = event.keys() - {"type", "subtype", "session_id", "uuid", "parent_tool_use_id"}
    uid = event.get("uuid")
    if not isinstance(uid, str) or not re.fullmatch(
            r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", uid):
        return None
    if event.get("subtype") == "status" and extra == {"status"} and event["status"] is None:
        return "status"
    if event.get("subtype") == "session_state_changed" and extra == {"state"}:
        if event["state"] == "running":
            return "running"
        if event["state"] == "idle":
            return "idle"
    return None


def _answer(events, session, model, effort, notices):
    initialized = False
    output = None
    for event in events:
        kind = event["type"]
        _require(event.get("parent_tool_use_id") is None, check="session")
        if kind == "system" and event.get("subtype") == "ui_invalidate":
            _require(event.get("session_id") in (None, session), check="session")
            continue
        _require(event.get("session_id") == session, check="session")
        if kind == "system":
            subtype = event.get("subtype")
            if initialized and subtype == "thinking_tokens":
                continue
            if subtype != "init":
                notice = _passive(event, session)
                _require(notice is not None and (notice != "idle" or output is not None),
                         check=system_check(event, initialized))
                notices.add(("after_init_" if initialized else "before_init_") + notice)
                continue
            _require(not initialized, check="duplicate_init")
            _require(event.get("model") == model, check="model")
            _require(event.get("tools") == [], check="tools")
            _require(event.get("mcp_servers") == [], check="mcp")
            _require(event.get("effort") in (None, effort), check="effort")
            _require(event.get("apiKeySource") in (None, "none"), check="provider")
            initialized = True
        elif kind == "rate_limit_event":
            _quota(event)
        elif kind == "assistant":
            _require(event.get("error") != "rate_limit", "claude_limit_reached")
            _require(not event.get("error"), check="provider")
            _require(initialized, check="missing_init")
            message = event["message"]
            _require(message["role"] == "assistant"
                     and message.get("stop_reason") in (None, "end_turn"), check="assistant")
            _require(message["model"] == model, check="model")
            _require(message.get("effort") in (None, effort), check="effort")
            for block in message["content"]:
                _require(block["type"] in ("text", "thinking", "redacted_thinking"), check="content")
                if block["type"] == "text":
                    _require(output is None, check="content")
                    output = block["text"]
                    _require(_text(output), check="content")
        elif kind == "result":
            _require(initialized, check="missing_init")
            _require(output is not None and event["subtype"] == "success"
                     and event["is_error"] is False
                     and type(event["num_turns"]) is int and event["num_turns"] == 1
                     and event.get("stop_reason", "end_turn") == "end_turn"
                     and event.get("permission_denials", []) == [], check="result")
            _require(event["result"] == output, check="result_text")
            _require(isinstance(event["modelUsage"], dict) and list(event["modelUsage"]) == [model],
                     check="usage")
            return output
        else:
            raise Hold("claude_unexpected_event", "claude")
    _require(initialized, "claude_incomplete", check="missing_init")
    raise Hold("claude_incomplete", "claude")


def exchange(*, model: str, effort: str, run_id: str, receive, organization) -> dict:
    """親が専用環境と追加利用停止を確認した上で呼び出す単発の交換。

    送信後の不明状態で再送しない。親の事前確認用コールバックの例外はそのまま返す。
    """
    _require(isinstance(model, str) and model in MODELS and effort in MODELS[model][1]
             and identifier(run_id) and run_id != "unknown" and callable(receive), "claude_invalid_request")
    stage, check = "auth", "account"
    try:
        plan = _authenticate(organization)
        stage, check = "initialize", "handshake"
        session = str(uuid.uuid4())
        observation = _Observation(session)
        args = ["--restricted", "--strict-mcp-config", "--disallowedTools", "mcp__*", "--no-chrome",
                "--tools", "", "--permission-mode", "dontAsk", "--session-id", session,
                "--model", model, "--effort", effort, "--prompt-suggestions", "false", "--print",
                "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--no-session-persistence", "--max-turns", "1"]
        with _collect(observation) as endpoint:
            env = dict(_ENV, CLAUDE_CODE_ENABLE_TELEMETRY="1", OTEL_LOGS_EXPORTER="otlp",
                       OTEL_METRICS_EXPORTER="none", OTEL_TRACES_EXPORTER="none",
                       OTEL_LOG_USER_PROMPTS="0", OTEL_LOG_TOOL_DETAILS="0",
                       OTEL_LOGS_EXPORT_INTERVAL="500", OTEL_BLRP_SCHEDULE_DELAY="250",
                       OTEL_EXPORTER_OTLP_PROTOCOL="http/json", OTEL_EXPORTER_OTLP_ENDPOINT=endpoint)
            with _client(args, env) as proc:
                pending = bytearray()
                events = _events(proc, pending)
                _initialize(proc, events, model, effort, session, plan)
                stage, check = "preflight", "notice"
                _drain(proc, events, pending, session)
                stage = "receive"
                prompt = receive()
                stage, check = "before_input", "notice"
                _require(_text(prompt) and not prompt.lstrip().startswith("/"), "claude_invalid_prompt",
                         check="prompt")
                _drain(proc, events, pending, session)
                begin_ns = time.time_ns()
                stage, check = "input_write", "pipe"
                _send(proc, dict(type="user", message=dict(role="user", content=prompt),
                                 parent_tool_use_id=None, session_id=session))
                stage, check = "response", "event"
                notices = set()
                output = _answer(events, session, model, effort, notices)
                stage, check = "exit", "trailing_event"
                end_ns = time.time_ns()
                proc.stdin.close()
                # The SDK can emit idle on either side of result. A second
                # result, or any other trailing event, still fails the turn.
                for event in events:
                    _require(_passive(event, session) == "idle")
                    notices.add("after_result_idle")
                check = "exit_status"
                _require(proc.wait(timeout=5) == 0)
        stage, check = "observation", "observation"
        _require(not observation.failed and observation.record is not None, "claude_missing_observation")
        records = [dict(observation.record, run_id=run_id)]
        confirm_observation(dict(vendor="Anthropic", model=model, effort=effort), minimum="request",
                            run_id=run_id, begin_ns=begin_ns, end_ns=end_ns, records=records)
        reply = dict(output=output, session_digest=hashlib.sha256(session.encode()).hexdigest(),
                     begin_ns=begin_ns, end_ns=end_ns, records=records)
        if notices:
            reply["claude_notices"] = sorted(notices)
        return reply
    except Hold as error:
        if stage == "receive":
            raise
        raise ClaudeFailure(error.args[0], stage, getattr(error, "protocol_check", None) or check) from None
    except Exception as error:
        if stage == "receive":
            raise
        kind = "io" if isinstance(error, (OSError, subprocess.SubprocessError)) else "format"
        raise ClaudeFailure("claude_exchange_failed", stage, kind) from None
