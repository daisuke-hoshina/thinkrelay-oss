"""Exact, owner-reviewed scope for a single Desktop development stage."""

import json
import re
import time

from . import adapter, candidate, experiment, long_job, mailbox
from .adapter import digest, encode
from .claude_adapter import MODELS
from .stage_evidence import validate_policy
from .validation import Hold, fields, identifier


def require(ok, reason="invalid_stage"):
    if not ok:
        raise Hold(reason, "stage")


def _paths(value):
    require(type(value) is list)
    if value:
        candidate.validate_paths(value)
        require(not any(name.lower().endswith((".log", ".jsonl", ".sqlite", ".db"))
                        for name in value), "unsafe_input")
    return set(value)


def head(root, base):
    require(candidate._id(root, "rev-parse", "--verify", "HEAD") == candidate._oid(base),
            "base_changed")


def _read(root, base, name):
    # Read the named blob, never a checkout, symlink, submodule, filter or dirty file.
    rows = candidate._git(root, "ls-tree", "-z", "--full-tree", base, "--", name)
    meta, sep, path = rows.partition(b"\t")
    require(sep and path == name.encode() + b"\0" and meta.startswith(b"100644 blob "),
            "unverified_input")
    oid = candidate._oid(meta[12:].decode())
    require(int(candidate._git(root, "cat-file", "-s", oid)) <= 65536, "input_too_large")
    return candidate._git(root, "cat-file", "blob", oid)


def inputs(root, plan, names):
    result = {}
    for name in names:
        value = _read(root, plan["scope"]["base"], name)
        require(digest(value) == plan["inputs"][name], "input_changed")
        result[name] = value
    return result


def _validate(scope):
    extra = ("evidence",) if isinstance(scope, dict) and "evidence" in scope else ()
    external = isinstance(scope, dict) and "external_review" in scope
    if external:
        require(extra, "external_review_requires_v2")
        extra += ("external_review",)
    fields(scope, "stage", "base", "purpose", "acceptance", "roles", "local", "checks", "expires_at", *extra)
    if extra:
        validate_policy(scope["evidence"])
    for name in ("purpose", "acceptance"):
        text = scope[name]
        require(type(text) is str and not mailbox.text_report(text, reply=False)["reasons"])
    roles = scope["roles"]
    require(type(roles) is dict and 4 <= len(roles) <= 8 and
            {"hub", "implementation", "test", "reviewer"} <= roles.keys())
    sent, outputs = set(), set()
    local = _paths(scope["local"])
    for slot, job in roles.items():
        require(identifier(slot))
        fields(job, "stage.role", "model", "effort", "read", "write")
        if external and slot == "reviewer":
            require(type(job["model"]) is str and re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", job["model"])
                    and job["effort"] in ("low", "medium", "high", "xhigh") and job["read"] == [],
                    "invalid_codex_reviewer")
        else:
            require(type(job["model"]) is str and job["model"] in MODELS and
                    job["effort"] in MODELS[job["model"]][1], "unsupported_role")
        read, write = _paths(job["read"]), _paths(job["write"])
        require((not write) == (slot in ("hub", "reviewer")) and not outputs & write,
                "wrong_assignment")
        sent.update(read)
        outputs.update(write)
    require(not local & (sent | outputs), "local_only")
    candidate.validate_paths(sorted(sent | local | outputs))
    if external:
        review = scope["external_review"]
        fields(review, "stage.external_review", "adapter", "paths", "criteria")
        require(review["adapter"] == "codex" and type(review["criteria"]) is str
                and not mailbox.text_report(review["criteria"], reply=False)["reasons"]
                and _paths(review["paths"]) == outputs, "invalid_review_scope")
    checks = scope["checks"]
    require(type(checks) is list and 1 <= len(checks) <= 8)
    seen = set()
    for task in checks:
        if isinstance(task, dict) and task.get("resource") in (experiment.PROFILE, long_job.PROFILE):
            require(extra and seen, "experiment_requires_v2_and_test")
            handler = long_job if task["resource"] == long_job.PROFILE else experiment
            handler.validate(task)
            require(task["id"] not in seen, "duplicate_operation")
            seen.add(task["id"])
            continue
        fields(task, "stage.check", "id", "argv", "files", "seconds", "resource")
        name = task["id"]
        require(identifier(name) and name not in seen and task["resource"] in ("cpu", "mock_gpu"))
        seen.add(name)
        require(type(task["seconds"]) is int and 1 <= task["seconds"] <= 60)
        files = _paths(task["files"])
        require(files <= (sent | outputs | local), "read_out_of_scope")
        args = task["argv"]
        require(type(args) is list and 3 <= len(args) <= 16 and
                args[:2] in (["/usr/bin/python3", "-IBS"], ["/usr/bin/mawk", "-f"]) and
                all(type(a) is str and a in files for a in args[2:]), "command_out_of_scope")
    require(checks[0]["id"] == "test" and
            set(roles["test"]["write"]) <= set(checks[0]["files"]) and
            set(roles["implementation"]["write"]) <= set(checks[0]["files"]), "test_required")
    return sent, local


def propose(root, partner, rid, scope):
    """Trusted TP preview. Does not enroll, queue or authorize anything."""
    require(partner["role"] == "thinking_partner" and identifier(rid), "wrong_role")
    sent, local = _validate(scope)
    require(type(scope["expires_at"]) is int and
            time.time() < scope["expires_at"] <= time.time() + 86400, "decision_expired")
    base = scope["base"]
    head(root, base)
    blobs = {}
    for name in sorted(sent | local):
        raw = _read(root, base, name)
        if name in sent:
            try:
                text = raw.decode("utf-8")
            except UnicodeError:
                raise Hold("unsafe_input", "stage") from None
            require(all(c.isprintable() or c in "\t\r\n" for c in text), "unsafe_input")
        blobs[name] = digest(raw)
    experiments = [task for task in scope["checks"] if task["resource"] in (experiment.PROFILE, long_job.PROFILE)]
    for task in experiments:
        handler = long_job if task["resource"] == long_job.PROFILE else experiment
        handler.confirm(root, task)
    version = "desktop-stage-v2" if "evidence" in scope else "desktop-stage-v1"
    review_route = {}
    if "external_review" in scope:
        require(type(rid) is str and re.fullmatch("[a-z][a-z0-9_-]{0,47}", rid), "invalid_review_id")
        config, stopped = adapter.inspect_project(root)
        selected = adapter.profile(config, "reviewer", "reviewer")
        role = scope["roles"]["reviewer"]
        require(not stopped and config["project_id"] == partner["project_id"]
                and selected["adapter"] == "codex" and selected["vendor"] == "OpenAI"
                and selected["model"] == role["model"] and selected["effort"] == role["effort"]
                and config["review"]["separation"] == "vendor", "review_profile_mismatch")
        review_route["review_route"] = dict(destination="OpenAI", adapter="codex", max_calls=1,
                                            config=digest(encode(config)), tools=False,
                                            isolated=True, independent_session=True)
    return dict(**review_route, protocol=version, project=partner["project_id"], pair=partner["pair_id"],
                request_id=rid, scope=json.loads(encode(scope)), inputs=blobs,
                destination="anthropic-claude-desktop", max_per_role=1, max_per_check=1,
                normal_subscription_only=True, extra_cost_limit=0, retry=False, fallback=False,
                stop_on=["withdrawal", "expiry", "conflict", "unknown", "limit", "failure"],
                egress=(["approval_conditions", "role_evidence", "hold_reasons"]
                        if "evidence" in scope else []) + ["purpose", "acceptance", "role_scopes", "approved_sources_via_hub",
                        "candidate_to_reviewer", "ids", "states", "durations", "verdict"]
                        + (["external_review_status", "review_reason"] if review_route else [])
                        + (["approved_experiment_metrics"] if experiments else [])
                        + (["pause_state"] if any(t["resource"] == long_job.PROFILE for t in experiments) else []))
