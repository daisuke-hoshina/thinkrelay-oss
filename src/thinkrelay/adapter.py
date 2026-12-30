"""Plan one bounded CLI exchange and keep its evidence in the prepared project."""

from contextlib import contextmanager, nullcontext
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import time

from . import claude_failure, isolation, runtime_sources
from .environment import hook_findings
from .profiles import confirm_observation
from .project import (CONFIG, PRIVATE, _checkout, _create, _directory, _entry,
                      _git, _read, _verify, inspect_project)
from .project_config import parse_config
from .validation import Hold, fields, identifier

VENDORS = {"codex": "OpenAI", "claude-code": "Anthropic"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def require(condition, code):
    if not condition:
        raise Hold(code, "adapter")


def profile(config, role, task_id):
    require(identifier(task_id) and identifier(role) and role in config["roles"], "invalid_role")
    override = config["tasks"].get(task_id, {})
    selected = dict(config["roles"][role], **override)
    adapter = selected["adapter"]
    model = selected["model"]

    def unsupported(reason, field):
        # Keep arbitrary task IDs and values private, while identifying the effective override.
        scope = "task" if field in override else "role"
        raise Hold(reason, f"{scope}.{role}.{field}")

    if model == "default" or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,100}", model):
        unsupported("explicit_model_required", "model")
    if adapter == "claude-code":
        from .claude_adapter import MODELS
        if model not in MODELS:
            unsupported("unsupported_claude_model", "model")
        if selected["effort"] not in MODELS[model][1]:
            unsupported("unsupported_effort", "effort")
    else:
        if model.startswith("claude-"):
            unsupported("unsupported_codex_model", "model")
        if selected["minimum_observation"] != "thread":
            unsupported("unsupported_observation", "minimum_observation")
        if selected["effort"] == "max":
            unsupported("unsupported_effort", "effort")
    return dict(selected, vendor=VENDORS[adapter], selection="task" if override else "role")


def plan(root, request, *, execution="isolated"):
    fields(request, "adapter", "role", "task_id", "run_id", "prompt", "expires_at")
    prompt, expires = request["prompt"], request["expires_at"]
    require(identifier(request["run_id"]) and type(prompt) is str and prompt.strip()
            and len(prompt.encode(errors="surrogatepass")) <= 65536
            and not re.search(r"[\ud800-\udfff\x00]", prompt), "invalid_job")
    require(type(expires) is int and time.time() < expires <= time.time() + 86400, "expired")
    config, stopped = inspect_project(root)
    require(not stopped, "project_stopped")
    selected = profile(config, request["role"], request["task_id"])
    if execution == "native":
        from .native import preview
        return dict(preview(root, config, {request["role"]: selected}, expires),
                    task_id=request["task_id"], run_id=request["run_id"], max_calls=1,
                    prompt_sha256=digest(prompt.encode()))
    require(execution == "isolated", "invalid_execution")
    sources = runtime_sources.select()
    sources.check_project(root)
    runtime_sources.require_supported(sources, selected["adapter"])
    findings = set(hook_findings(root, home=sources.login))
    if "project_hooks" in findings:
        from .project_hooks import only_managed
        require(only_managed(root), "project_hooks_unverified")
        findings.remove("project_hooks")
    if sources.mode != "dedicated":
        # Only reachable for an explicitly verified product/version. Never trust a
        # previously printed diagnostic or a probe result supplied by the caller.
        from . import login_probe, project_doctor
        require(project_doctor._probe_isolation(), "isolation_unverified")
        require(login_probe.probe(selected["adapter"]), "adapter_isolation_unverified")
        if login_probe.exclusions(sources.mode, findings, ["verified"]) == "excluded_in_probe":
            findings.remove("global_hooks")
    if findings:
        raise Hold(sorted(findings)[0], "adapter")
    head = _git(root, "rev-parse", "--verify", "HEAD").strip()
    require(re.fullmatch(b"[0-9a-f]{40}", head), "unverified_repository")
    item = dict(schema_version=1, project_id=config["project_id"], base=head.decode(),
                config=digest(encode(config)), location=digest(os.fsencode(root)),
                role=request["role"], task_id=request["task_id"], run_id=request["run_id"],
                prompt_sha256=digest(prompt.encode()), expires_at=expires, max_calls=1,
                additional_cost_limit=0, usage_policy="included_only", launch_authorized=False,
                login_source=sources.mode, isolation_policy="isolated-home-v2",
                login_concurrency="exclusive_per_profile",
                tools=False, account_access=True, network=True, **selected)
    item["runtime"] = isolation.fingerprint(selected["adapter"])
    require(sources == runtime_sources.select(), "plan_changed")
    return dict(item, approval=digest(encode(item)))


@contextmanager
def private_area(root, name):
    with _checkout(root) as (directory, git):
        config = parse_config(_read(directory, CONFIG))
        _verify(directory, git, config["project_id"])
        with _directory(directory, PRIVATE) as area, _directory(area, name) as fd:
            yield fd


@contextmanager
def run_folder(root, key, *, create=False):
    require(identifier(key), "invalid_run")
    name = "run-" + key
    with private_area(root, "sessions") as sessions:
        if create:
            try:
                os.mkdir(name, mode=0o700, dir_fd=sessions)
            except FileExistsError:
                raise Hold("already_reserved", "run") from None
            os.fsync(sessions)
        with _directory(sessions, name) as fd:
            info = os.fstat(fd)
            require(stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.geteuid(),
                    "unsafe_run_directory")
            yield fd


def login_recovery(next_action):
    """A change invalidates the plan. Guidance never permits a second attempt."""
    return dict(reason="login_changed", next_action=next_action, retry=False,
                requires_replan=True, requires_new_approval=True, launch_authorized=False)


def _diagnostic_record(fd, item, failure):
    from .cli import _decode
    plan = item.copy()
    approval = plan.pop("approval")
    require(approval == digest(encode(plan)) and plan["adapter"] == "claude-code", "invalid_diagnostic")
    intent = _entry(fd, "intent") is not None
    failure.validate_intent(intent)
    marker = _read(fd, "intent" if intent else "not_sent", private=True)
    if intent:
        value = _decode(marker, "intent")
        fields(value, "intent", "at_ns")
        require(type(value["at_ns"]) is int and value["at_ns"] > 0 and marker == encode(value),
                "invalid_diagnostic")
    else:
        require(marker == b"preflight\n", "invalid_diagnostic")
    record = failure.record()
    # Correlate with this run without exporting job data, IDs or approval values.
    binding = digest(encode([item, record]) + marker)
    return encode(dict(failure=record, binding=binding))


def _read_diagnostic(fd, run_id):
    from .cli import _decode
    try:
        job = _decode(_read(fd, "plan", private=True), "plan")
        raw = _read(fd, "diagnostic", private=True)
        failure = claude_failure.decode(_decode(raw, "diagnostic")["failure"])
        require(job["run_id"] == run_id and not _entry(fd, "login_changed")
                and not _entry(fd, "proof") and bool(_entry(fd, "intent")) != bool(_entry(fd, "not_sent"))
                and (not _entry(fd, "artifact") or failure.stage in ("save_proof", "save_artifact"))
                and raw == _diagnostic_record(fd, job, failure), "invalid_diagnostic")
        return dict(reason=failure.args[0], **failure.diagnostic())
    except (KeyError, TypeError, ValueError, OSError, RecursionError, Hold):
        raise Hold("invalid_diagnostic", "adapter") from None


def verified_receipt(fd, run_id, *, result=False):
    """Read an existing proof without probing or taking the execution lock."""
    from .cli import _decode
    try:
        record = _decode(_read(fd, "proof", private=True), "proof")
        raw = _read(fd, "artifact", private=True)
        job = _decode(_read(fd, "plan", private=True), "plan")
        intent = _decode(_read(fd, "intent", private=True), "intent")
        fields(intent, "intent", "at_ns")
        token = job.pop("approval")
        require(type(intent["at_ns"]) is int and intent["at_ns"] > 0
                and token == digest(encode(job)) and not _entry(fd, "not_sent"),
                "damaged_result")
        job["approval"] = token
        require(job["run_id"] == record["run_id"] == run_id
                and job["approval"] == record["approval"]
                and record["artifact_sha256"] == digest(raw), "damaged_result")
        samples = [dict(row, run_id=run_id, **record["observed"])
                   for row in record["samples"]]
        reply = dict(output=raw.decode(), records=samples,
            session_digest=record["session_digest"], begin_ns=record["begin_ns"],
            end_ns=record["end_ns"])
        if "tool_uses" in record:
            reply["tool_uses"] = record["tool_uses"]
        if "claude_notices" in record:
            reply["claude_notices"] = record["claude_notices"]
        _, expected = _proof(job, reply)
        require(encode(record) == encode(expected), "damaged_result")
        detail = expected
        if result:
            detail["output"] = raw.decode()
        return detail
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError):
        raise Hold("damaged_result", "adapter") from None


def status(root, run_id, *, stop=False, result=False):
    with run_folder(root, run_id) as fd:
        if stop and not _entry(fd, "stop"):
            _create(fd, "stop", b"stop\n")
        stopped = bool(_entry(fd, "stop"))
        phase = "unknown"
        detail = {}
        if _entry(fd, "diagnostic"):
            detail["diagnostic"] = _read_diagnostic(fd, run_id)
            if _entry(fd, "not_sent"):
                phase = "not_sent"
        elif _entry(fd, "login_changed"):
            # Only a complete, consistent preflight record establishes non-delivery.
            before = not _entry(fd, "intent")
            require(not _entry(fd, "proof") and not _entry(fd, "artifact")
                    and bool(_entry(fd, "not_sent")) == before
                    and _read(fd, "login_changed", private=True) ==
                    (b"before_intent\n" if before else b"after_intent\n"), "damaged_result")
            if before:
                require(_read(fd, "not_sent", private=True) == b"preflight\n", "damaged_result")
                phase = "not_sent"
            detail["recovery"] = login_recovery(
                "recheck_login_and_replan" if before and not stopped else "reconcile_original")
        elif _entry(fd, "proof"):
            detail = verified_receipt(fd, run_id, result=result)
            phase = "verified"
        elif _entry(fd, "not_sent") and not _entry(fd, "intent"):
            phase = "not_sent"
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                phase = "running"
        return dict(detail, run_id=run_id, status=phase, stop_requested=stopped, retry=False)


_CLAUDE_NOTICES = frozenset({"before_init_status", "after_init_status", "before_init_running",
                             "after_init_running", "after_init_idle", "after_result_idle"})


def _proof(item, reply):
    notices = None
    # Old receipts without the event count remain readable. A Desktop Codex
    # review must explicitly establish the count from this execution.
    tools = None
    if isinstance(reply, dict) and "tool_uses" in reply:
        reply = reply.copy()
        tools = reply.pop("tool_uses")
        require(item["adapter"] == "codex" and type(tools) is int and tools == 0, "tool_attempt")
    if isinstance(reply, dict) and "claude_notices" in reply:
        reply = reply.copy()
        notices = reply.pop("claude_notices")
        require(item["adapter"] == "claude-code" and type(notices) is list
                and 0 < len(notices) <= len(_CLAUDE_NOTICES)
                and all(type(n) is str and n in _CLAUDE_NOTICES for n in notices)
                and notices == sorted(set(notices)), "invalid_artifact")
    fields(reply, "reply", "output", "session_digest", "begin_ns", "end_ns", "records")
    require(isinstance(reply["session_digest"], str)
            and re.fullmatch("[0-9a-f]{64}", reply["session_digest"]), "invalid_session")
    require(isinstance(reply["output"], str) and reply["output"].strip(), "invalid_artifact")
    raw = reply["output"].encode()
    require(len(raw) <= 65536, "invalid_artifact")
    selection = {k: item[k] for k in ("vendor", "model", "effort")}
    proof = confirm_observation(selection, run_id=item["run_id"], begin_ns=reply["begin_ns"],
                                end_ns=reply["end_ns"], records=reply["records"],
                                minimum=item["minimum_observation"])
    proof.update(session_digest=reply["session_digest"], artifact_sha256=digest(raw),
                 approval=item["approval"])
    if tools is not None:
        proof["tool_uses"] = tools
    if notices:
        proof["claude_notices"] = notices
    return raw, proof


def run(root, request, approval, *, guard=None, send_guard=nullcontext):
    item = plan(root, request)
    require(approval == item["approval"], "approval_mismatch")
    with run_folder(root, item["run_id"], create=True) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _create(fd, "plan", encode(item))
        started = time.time()

        def indicate(name):
            # Advisory only. No execution or retry decision reads these markers.
            try:
                _create(fd, name, b"1\n")
            except OSError:
                pass

        def check(*, starting=False):
            require(started <= time.time() < item["expires_at"], "expired")
            require(not _entry(fd, "stop"), "run_stopped")
            for name in ("STOP", "disabled"):
                require(not os.path.lexists(root / PRIVATE / "state" / name), "project_stopped")
            if guard:
                guard()
            if starting:
                indicate("observer-acquired")
                # A peer may have stopped, or the project may have changed, while
                # this worker was waiting for exclusive use of the sign-in.
                with send_guard():
                    require(plan(root, request) == item, "plan_changed")

        check.login_wait = lambda: indicate("observer-wait")

        def authorize(handoff=None):
            with send_guard():
                require(plan(root, request) == item, "plan_changed")
                check()
                _create(fd, "intent", encode({"at_ns": time.time_ns()}))
                if handoff is not None:
                    handoff()

        saving = None
        try:
            check()
            reply = isolation.exchange(item, request["prompt"], check, authorize)
            require(_entry(fd, "intent"), "missing_authorization")
            check()
            saving = "verify_reply"
            raw, proof = _proof(item, reply)
            saving = "save_artifact"
            _create(fd, "artifact", raw)
            saving = "save_proof"
            _create(fd, "proof", encode(proof))
        except (OSError, ValueError, TypeError, subprocess.SubprocessError, RecursionError, Hold) as error:
            before = not _entry(fd, "intent")
            if before:
                _create(fd, "not_sent", b"preflight\n")
            if saving and item["adapter"] == "claude-code":
                reason = error.args[0] if isinstance(error, Hold) else "adapter_incomplete"
                error = claude_failure.ClaudeFailure(reason, saving, "evidence", parent=True)
            if isinstance(error, claude_failure.ClaudeFailure):
                try:
                    _create(fd, "diagnostic", _diagnostic_record(fd, item, error))
                except OSError:
                    raise Hold("diagnostic_write_failed", "adapter") from None
                raise error from None
            if isinstance(error, Hold):
                if error.args[0] == "login_changed":
                    _create(fd, "login_changed", b"before_intent\n" if before else b"after_intent\n")
                raise
            raise Hold("adapter_incomplete", "adapter") from None
    return status(root, item["run_id"])
