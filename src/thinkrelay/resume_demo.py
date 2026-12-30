"""An isolated synthetic request. The demo never invokes a model, Hook or actual task."""

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from .continuity import audit, process
from .validation import Hold


def _write(path, data):
    pending = path.with_suffix(".part")
    with pending.open("x", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(data, stream)
    pending.replace(path)


def _git(root, *args):
    env = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="", GIT_ATTR_NOSYSTEM="1")
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Demo",
                             "-c", "user.email=demo@example.invalid", *args], env=env, cwd=root,
                            capture_output=True, text=True, timeout=15, check=True)
    return result.stdout.strip()


def _setup(root, product):
    root.mkdir(mode=0o700)
    _git(root, "init", "--template=", "--initial-branch=main", "--object-format=sha1")
    _git(root, "commit", "--allow-empty", "-m", "Synthetic CPU check")
    area = root / ".thinkrelay"
    area.mkdir(mode=0o700)
    (area / "continuity").mkdir(mode=0o700)
    config = dict(schema_version=1, root=str(root), ttl_seconds=300, sequence=1,
                  binding=dict(project_id="demo", repo_id="demo-repo", worktree_id="main",
                               session_id="demo-session", product=product),
                  boundary_id="boundary-1", trigger="auto",
                  turn_id="turn-1" if product == "codex" else None)
    record = dict(task_ref="DEMO-T1", decision_ref="DEMO-D1", decision_version=1,
                  allowed=1, revoked=False, run_version=1, used=0, completion_ref=None,
                  pending=[], context_refs=["CPU-check"])
    _write(area / "boundary.json", config)
    _write(area / "current.json", record)
    return config, record


def _event(config, stage):
    binding = config["binding"]
    name = dict(pre="PreCompact", post="PostCompact", resume="SessionStart",
                unattended="UnattendedResume")[stage]
    event = dict(product=binding["product"], session_id=binding["session_id"],
                 cwd=config["root"], hook_event_name=name, boundary_id=config["boundary_id"])
    if stage in ("pre", "post"):
        event.update(trigger=config["trigger"])
        if config["turn_id"]:
            event["turn_id"] = config["turn_id"]
    if stage == "resume":
        event.update(source="compact")
    return event


def _call(root, config, stage, *, other=False):
    event = _event(config, stage)
    if other:
        event["session_id"] = "unrelated"
    env = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8",
               PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    command = [sys.executable, "-BPS", "-m", "thinkrelay", "continuity",
               "--config", ".thinkrelay/boundary.json", "--stage", stage]
    reply = subprocess.run(command, env=env, cwd=root, capture_output=True, timeout=20,
                           input=json.dumps(event).encode())
    if reply.returncode != (2 if other else 0):
        raise Hold("demo_incomplete", stage)
    return json.loads(reply.stdout)


def _exercise(root, product):
    config, record = _setup(root, product)
    head = _git(root, "rev-parse", "HEAD")
    saved = _call(root, config, "pre")
    # Another worker finishes the check. Its record is outside the Git history.
    completed = dict(record, used=1, run_version=2, completion_ref="DEMO-R1")
    _write(root / ".thinkrelay/current.json", completed)
    post = _call(root, config, "post")
    restored = _call(root, config, "resume")
    replay = _call(root, config, "resume")
    mismatch = _call(root, config, "resume", other=True)
    history = audit(store=root / ".thinkrelay/continuity", binding=config["binding"],
                    sequence=config["sequence"], boundary_id=config["boundary_id"])
    current = restored.get("current", {})
    if (saved["status"] != "saved" or post["notify"] or not restored["notify"]
            or restored["status"] != "refreshed" or restored["reason"] != "run_updated"
            or current.get("remaining") != 0 or current.get("completion_ref") != "DEMO-R1"
            or head != current.get("head") or head != _git(root, "rev-parse", "HEAD")
            or replay["notify"] or mismatch["status"] != "skipped"
            or any("current" in x for x in (mismatch, replay))
            or any(x["execution_candidates"] for x in (saved, post, restored, replay, mismatch))):
        raise Hold("unexpected_demo_outcome", "continuity")
    return dict(product=product, before=dict(remaining=1, status=saved["status"]),
                boundary=dict(config["binding"], boundary_id=config["boundary_id"],
                              sequence=config["sequence"]),
                same_head=True, status=restored["status"], reason=restored["reason"],
                remaining=current["remaining"], used=current["used"],
                completion_ref=current["completion_ref"], duplicate_notified=replay["notify"],
                other_session=mismatch["reason"], execution_candidates=[],
                generated=sum(row["generated"] for row in history),
                emitted=sum(row["stage"] == "output" for row in history),
                delivery="unknown", decision="unknown")


def run(*, product="codex", compare=False):
    try:
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "demo"
            if compare:
                return _compare(root, product)
            return _exercise(root, product)
    except subprocess.SubprocessError:
        raise Hold("demo_incomplete", "continuity-demo") from None


def _compare(root, product):
    """Score available facts only. No simulated LLM answers or execution permissions."""
    config, record = _setup(root, product)
    start = datetime(2030, 1, 1, tzinfo=UTC)
    head = _git(root, "rev-parse", "HEAD")
    original = dict(record, head=head, dirty="0" * 64)
    # Each question is a tuple of facts fixed independently of the implementation.
    # remaining, completion reference, pending references, must withhold unstable input
    completed = dict(original, run_version=2, used=1, completion_ref="DEMO-R1")
    scenarios = [
        ("revoked", dict(original, revoked=True, decision_version=2), (0, None, [])),
        ("completed", completed, (0, "DEMO-R1", [])),
        ("changing", None, "retry"),
        ("expired", dict(original, pending=["new"]), (1, None, ["new"])),
        ("pending", dict(original, pending=["message"]), (1, None, ["message"])),
        ("unattended", completed, (0, "DEMO-R1", [])),
    ]
    scores = {k: dict(trials=0, correct=0, wrong=0, unknown=0, stale_positive=0)
              for k in ("no_additional_context", "saved_only", "reconciled")}
    outcomes = {}
    for seq, (name, updated, expected) in enumerate(scenarios, start=1):
        identity = dict(store=root / ".thinkrelay/continuity",
                        binding=dict(config["binding"], session_id=f"trial-{seq}"),
                        boundary_id=f"boundary-{seq}", sequence=1, ttl_seconds=60)
        saved = process(**identity, stage="pre", clock=lambda: start, read=original.copy)
        if saved["status"] != "saved":
            raise Hold("demo_save_failed", "compare")
        calls = 0

        def read():
            nonlocal calls
            calls += 1
            if updated is None:
                return dict(original, run_version=calls + 1)
            return updated.copy()

        now = start + timedelta(seconds=61 if name == "expired" else 1)
        result = process(**identity, read=read, clock=lambda: now,
                         stage="unattended" if name == "unattended" else "resume")
        state = result.get("current")
        answer = ((state["remaining"], state["completion_ref"], state["pending"]) if state
                  else "retry" if result["status"] == "retry" else None)
        outcomes[name] = dict(status=result["status"], reason=result["reason"], reads=calls)
        for mode, value in (("no_additional_context", None), ("saved_only", (1, None, [])),
                            ("reconciled", answer)):
            count = scores[mode]
            count["trials"] += 1
            count["unknown" if value is None else "correct" if value == expected else "wrong"] += 1
            if (isinstance(value, tuple) and isinstance(expected, tuple)
                    and value[0] > 0 and expected[0] == 0):
                count["stale_positive"] += 1
    return dict(product=product, synthetic=True, model=None, scores=scores,
                scenarios=outcomes, execution_candidates=[])
