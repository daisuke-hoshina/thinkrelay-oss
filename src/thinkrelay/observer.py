"""Read-only snapshots for the Observer. Never connect to the writable ledger."""

from contextlib import contextmanager
import os
import re
import stat
import unicodedata

from . import adapter, observer_signals, project
from .adapter import digest, encode
from .cli import _decode
from .project import _directory, _entry, _read
from .project_config import parse_config
from .validation import Hold, Refusal, fields, identifier


STAGES = {"briefs": "hub", "implementation": "implementation", "test": "test",
          "review-0": "reviewer", "fix": "implementation", "review-1": "reviewer"}
PHASES = ("discussion", "waiting", "running", "unknown", "reported", "verified")
# Never echo arbitrary text in a hold file (including strings shaped like tokens).
_REASONS = frozenset("""
    claude_protocol claude_exchange_failed claude_timeout claude_missing_observation
    claude_auth_unverified claude_unexpected_event claude_incomplete claude_cost_unverified
    claude_limit_reached claude_effort_unverified claude_model_unverified
    claude_organization_unverified codex_protocol codex_limit_reached codex_timeout
    codex_auth_unverified codex_cost_unverified codex_model_unverified codex_effort_unverified
    unconfirmed_profile unconfirmed_observation insufficient_observation_scope
    adapter_failed adapter_timeout adapter_incomplete preflight_failed preflight_timeout
    expired project_stopped withdrawn run_stopped login_changed login_busy worker_held
    plan_changed unverified_runtime invalid_diagnostic diagnostic_write_failed
    approval_mismatch already_reserved damaged_result unverified_job isolation_unverified
""".split())
_ERRORS = (Refusal, OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError)


def _require(ok):
    if not ok:
        raise Hold("observer_unverified", "watch")


def _value(fd, name):
    return _decode(_read(fd, name, private=True), "watch")


@contextmanager
def _private(parent, name):
    with _directory(parent, name) as fd:
        info = os.fstat(fd)
        _require(stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.geteuid())
        yield fd


def _project_info(area):
    """Optional owner progress and project-wide Compact hints, independent of Hub runs."""
    progress, compact = None, []
    with _private(area, "state") as state:
        if _entry(state, "progress.json"):
            value = _value(state, "progress.json")
            fields(value, "progress", "request", "step", "phase", "revision", "pending_reports")
            n = value["pending_reports"]
            _require(identifier(value["request"]) and identifier(value["step"])
                     and value["phase"] in PHASES and (n is None or type(n) is int and 0 <= n < 10**9)
                     and type(value["revision"]) is int and 0 <= value["revision"] < 10**12)
            progress = value
        for product in ("codex", "claude"):
            name = "observer-compact-" + product
            info = _entry(state, name)
            if info:
                value = _value(state, name)
                _require(value["format"] == "compact-1"
                         and value["stage"] in ("pre", "post", "resume", "unattended")
                         and value["status"] in ("saved", "verified", "refreshed", "fresh_only",
                                                 "retry", "skipped"))
                compact.append(dict(product=product, stage=value["stage"], status=value["status"],
                                    time=int(info.st_mtime)))
    return progress, compact


def _message(text):
    # Only opt-in, validated Hub briefs and reviewer findings, never a raw transcript.
    _require(type(text) is str and text.strip() and len(text.encode()) <= 2048)
    flat = " ".join(text.split())
    if (not all(c.isprintable() and unicodedata.category(c)[0] != "C" for c in flat)
            or re.search(r"(?i)(?:secret|password|bearer|token|api[_ -]?key|credential|authorization|"
                         r"approval|sk-|/home/|/Users/|https?://|@|[a-z0-9_+/=-]{32})", flat)):
        return "［非表示］"
    return flat if len(flat) <= 280 else flat[:279] + "…"


def _interpret(stage, output, row, details):
    if stage == "briefs":
        response = _decode(output.encode(), "briefs")
        fields(response, "briefs", "implementation", "test")
        _require(all(isinstance(v, str) and v.strip() and len(v.encode()) <= 2048
                     for v in response.values()))
        if details:
            row["briefs"] = {k: _message(v) for k, v in response.items()}
    elif stage.startswith("review-"):
        response = _decode(output.encode(), "review")
        fields(response, "review", "verdict", "finding")
        verdict = response["verdict"]
        _require(verdict in ("pass", "reject"))
        if verdict == "reject":
            finding = _message(response["finding"])
            if details:
                row["finding"] = finding
        else:
            _require(response["finding"] == "")
        row["verdict"] = verdict


def _stage(fd, sessions, plan, stage, details, events):
    role = STAGES[stage]
    profile = plan["profiles"][role]
    _require(profile["adapter"] in adapter.VENDORS
             and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,100}", profile["model"])
             and profile["effort"] in ("minimal", "low", "medium", "high", "xhigh", "max"))
    row = dict(stage=stage, role=role, adapter=profile["adapter"], model=_message(profile["model"]),
               effort=profile["effort"], state="pending", observation=None)
    if details and stage in ("implementation", "test", "fix"):
        row["file"] = _message(plan["files"][role])
    start, done, held = (p + stage for p in ("started-", "done-", "hold-"))
    if not _entry(fd, start):
        _require(not _entry(fd, done) and not _entry(fd, held))
        return row
    token = _value(fd, start)
    _require(re.fullmatch("[0-9a-f]{64}", token))
    events.append((_entry(fd, start).st_mtime_ns, stage, "started"))
    row["state"] = "started"
    if _entry(fd, held):
        reason = _value(fd, held)
        _require(type(reason) is str and not _entry(fd, done))
        row.update(state="hold", reason=reason if reason in _REASONS else "unverified")
        events.append((_entry(fd, held).st_mtime_ns, stage, "hold"))
    rid = "flow-" + plan["request_id"] + "-" + stage
    if not _entry(sessions, "run-" + rid):
        _require(not _entry(fd, done))
        return row
    with _private(sessions, "run-" + rid) as run:
        job = _value(run, "plan")
        _require(job.pop("approval") == token and digest(encode(job)) == token
                 and job["run_id"] == rid and job["role"] == job["task_id"] == role
                 and all(job[k] == plan[k] for k in ("project_id", "location", "base", "config"))
                 and all(job[k] == v for k, v in profile.items()))
        for name, state in (("observer-wait", "login_wait"), ("observer-acquired", "preflight"),
                            ("intent", "intent"), ("not_sent", "not_sent"), ("stop", "stopped")):
            info = _entry(run, name)
            if not info:
                continue
            if name == "intent":
                intent = _value(run, name)
                _require(type(intent["at_ns"]) is int and intent["at_ns"] > 0)
            else:
                expected = {"not_sent": b"preflight\n", "stop": b"stop\n"}.get(name, b"1\n")
                _require(_read(run, name, private=True) == expected)
            events.append((info.st_mtime_ns, stage, state))
            if state == "stopped" or row["state"] != "hold":
                row["state"] = state
        _require(not (_entry(run, "not_sent") and _entry(run, "intent")))
        if _entry(run, "diagnostic"):
            diagnostic = adapter._read_diagnostic(run, rid)
            _require(not _entry(fd, held) or diagnostic["reason"] == _value(fd, held))
            row["diagnostic"] = diagnostic
            row["state"] = "hold"
        if _entry(fd, done):
            _require(not any(_entry(run, k) for k in ("diagnostic", "login_changed", "stop")))
            receipt = adapter.verified_receipt(run, rid, result=True)
            output = receipt.pop("output")
            evidence = dict(receipt, status="verified", stop_requested=False, retry=False)
            _require(_read(fd, done, private=True) == encode(evidence)
                     and receipt["approval"] == token)
            _interpret(stage, output, row, details)
            if "file" in row:
                row["lines"] = len(output.splitlines())
            row.update(state="collected", observation=receipt["scope"])
            events.append((_entry(fd, done).st_mtime_ns, stage, row.get("verdict", "collected")))
    return row


def _flow(parent, sessions, config, location, rid, details):
    with _private(parent, "flow-" + rid) as fd:
        plan = _value(fd, "plan")
        token = plan.pop("approval")
        _require(digest(encode(plan)) == token and plan["request_id"] == rid
                 and plan["project_id"] == config["project_id"] and plan["location"] == location
                 and plan["protocol"] == "python-pair-1")
        created = _value(fd, "created")
        _require(type(created) is int and 0 < created < 10**11)
        events = []
        revised = bool(_entry(fd, "started-fix"))
        stages = list(STAGES) if revised else list(STAGES)[:4]
        rows = [_stage(fd, sessions, plan, s, details, events) for s in stages]
        tests = []
        for i in range(1 + revised):
            name = "test-" + str(i)
            if _entry(fd, name):
                passed = _value(fd, name)["passed"]
                _require(type(passed) is bool)
                tests.append(passed)
                events.append((_entry(fd, name).st_mtime_ns, name, "pass" if passed else "fail"))
        if revised:
            _require(rows[3].get("verdict") == "reject")
        running = observer_signals.running(fd)
        status = "running" if running else "unconfirmed"
        if any(r["state"] in ("stopped", "hold", "not_sent") for r in rows):
            status = "hold"
        if _entry(fd, "revoked"):
            status = "revoked"
        if _entry(fd, "report"):
            report = _value(fd, "report")
            revision = str(int(revised))
            test_record = _value(fd, "test-" + revision)
            observed = {s: {k: v for k, v in _value(fd, "done-" + s).items()
                            if k in ("scope", "observed", "run_id")} for s in stages}
            _require(status in ("running", "unconfirmed") and report["request_id"] == rid
                     and report["complete"] is True and report["status"] == "verified"
                     and report["observations"] == observed
                     and report["push_authorized"] is report["merge_authorized"] is False
                     and type(report["revisions"]) is int
                     and report["revisions"] == len(tests) == 1 + revised and tests[-1]
                     and all(r["state"] == "collected" for r in rows)
                     and rows[-1].get("verdict") == "pass"
                     and report["snapshot"]["spec_ref"] == token
                     and report["snapshot"]["base_sha"] == plan["base"]
                     and report["snapshot"]["evidence_ref"] == digest(encode(test_record))
                     and report["snapshot"]["target_sha"] == _value(fd, f"revision-{revision}.json"))
            status = "reported"
            events.append((_entry(fd, "report").st_mtime_ns, "hub", status))
        # A final negative verdict has no success report. Only describe the
        # observed limit, never infer a particular exit code or grant a retry.
        outcome = {}
        if (status == "unconfirmed" and running is False and revised and len(tests) == 2
                and type(plan.get("max_corrections")) is int and plan["max_corrections"] == 1
                and all(r["state"] == "collected" for r in rows)
                and rows[-1].get("verdict") == "reject"):
            status = "hold"
            outcome["review_limit_reached"] = True
        return dict(request_id=rid, status=status, created=created, stages=rows, tests=tests, **outcome,
                    events=[dict(time=ns // 10**9, stage=stage, event=event)
                            for ns, stage, event in sorted(events, key=lambda e: e[0])],
                    config_changed=plan["config"] != digest(encode(config)))


def snapshot(root, request_id=None, *, details=False):
    """Take a lock-free observation. No CLI, status mutation, SQLite recovery or Hook."""
    if request_id is not None:
        _require(identifier(request_id) and len(request_id) <= 60)
    _require(not details or request_id is not None)
    with project._checkout(root, observe=True) as (directory, git):
        raw = _read(directory, project.CONFIG)
        config = parse_config(raw)
        pid = config["project_id"]
        stopped = project._verify(directory, git, pid)
        location = digest(os.fsencode(root))
        with _private(directory, project.PRIVATE) as area, _private(area, "artifacts") as parent, \
                _private(area, "sessions") as sessions:
            progress, compact = _project_info(area)
            if request_id is None:
                names = [n for n in os.listdir(parent) if n.startswith("flow-")
                         and identifier(n[5:]) and len(n[5:]) <= 60]
                names.sort(key=lambda n: _entry(parent, n).st_mtime_ns, reverse=True)
            else:
                names = ["flow-" + request_id]
            flows = []
            for name in names[:8]:
                try:
                    flow = _flow(parent, sessions, config, location, name[5:], details)
                except _ERRORS:
                    flow = dict(request_id=name[5:], status="unverified")
                flows.append(flow)
        _require(raw == _read(directory, project.CONFIG)
                 and stopped == project._verify(directory, git, pid))
    return dict(project_id=pid, stopped=stopped, progress=progress, compact=compact,
                flows=flows, omitted=max(len(names) - len(flows), 0), launch_authorized=False)
