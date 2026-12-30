"""Run a local review of a deliberately broken job filter and its correction."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier

from parallel_demo import JOBS, PROFILES, setup
from thinkrelay import Ledger
from thinkrelay.validation import Refusal


# This is the entire synthetic repository's program. Never execute submitted code.
PROGRAM = '''import json
import sys


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


try:
    jobs = json.loads(sys.stdin.buffer.read().decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(jobs, list):
        raise ValueError
    seen, failed = set(), []
    for job in jobs:
        if not isinstance(job, dict) or job.keys() != {"job_id", "status"}:
            raise ValueError
        key = job["job_id"]
        if (not isinstance(key, str) or not key.strip() or key in seen
                or job["status"] not in ("success", "failed")):
            raise ValueError
        seen.add(key)
        if job["status"] == "failed":
            failed.append(key)
except (ValueError, RecursionError):
    print("invalid jobs", file=sys.stderr)
    sys.exit(2)
print(json.dumps(failed))
'''
BROKEN = PROGRAM.replace("json.dumps(failed)", 'json.dumps(failed or (["A"] if jobs else []))')
SUCCESS = {"job_id": "A", "status": "success"}
# A missing expected output means the example must reject the entire input.
CASES = [
    ("mixed", json.dumps(JOBS), ["C", "B"]),
    ("all-success", json.dumps([SUCCESS]), []),
    ("empty", "[]", []),
    ("duplicate", json.dumps([SUCCESS, SUCCESS]), None),
    ("unknown", json.dumps([dict(SUCCESS, status="pending")]), None),
    ("missing", '[{"job_id":"X"}]', None),
    ("malformed", "[", None),
    ("non-array", "{}", None),
    ("non-object", "[null]", None),
    ("extra", json.dumps([dict(SUCCESS, extra=True)]), None),
    ("blank", json.dumps([dict(SUCCESS, job_id=" ")]), None),
    ("invalid-id", json.dumps([dict(SUCCESS, job_id=3)]), None),
    ("partial", json.dumps([JOBS[0], {}]), None),
]


def digest(content):
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def git(*args):
    # Run only inside the new temporary project. Ignore global Git settings and hooks.
    env = dict(PATH=os.defpath, LANG="C.UTF-8", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Demo",
         "-c", "user.email=demo@example.invalid", *args], env=env, text=True, timeout=10
    ).strip()


def commit(label):
    git("add", "--", "src")
    git("commit", "--quiet", "--allow-empty", "-m", label)
    return git("rev-parse", "HEAD")


def inspect_candidate(base, spec, expected_code):
    """Re-read the committed program and cases, checking the whole input contract."""
    sha = git("rev-parse", "HEAD")
    code = git("show", sha + ":src/aggregate/jobs.py")
    conditions = git("show", sha + ":src/tests/cases.json")
    if code != expected_code.strip() or json.loads(conditions) != [list(case) for case in CASES]:
        raise RuntimeError("unexpected fixture contents")
    results = []
    for name, data, expected in json.loads(conditions):
        p = subprocess.run([sys.executable, "-IBS", "-c", code], input=data, text=True,
                           capture_output=True, timeout=5, env={"PATH": os.defpath})
        if expected is None:
            passed = p.returncode == 2 and not p.stdout and p.stderr == "invalid jobs\n"
        else:
            passed = p.returncode == 0 and not p.stderr and json.loads(p.stdout) == expected
        results.append(dict(case=name, passed=passed, output=p.stdout.strip(), code=p.returncode))
    evidence = json.dumps(dict(target=sha, results=results), sort_keys=True)
    evidence_ref = digest(evidence)
    Path("inbox", evidence_ref).write_text(evidence, encoding="utf-8")
    snapshot = dict(base_sha=base, target_sha=sha, spec_ref=spec,
                    conditions_ref=digest(conditions), evidence_ref=evidence_ref)
    return snapshot, [r for r in results if not r["passed"]]


def run(folder, change=None):
    registry, hub, partner, request, assignments = setup(folder)
    request["payload"]["review_required"] = True
    spec = request["payload"]["spec_ref"]
    rid = request["request_id"]
    project = registry["projects"]["A"]
    revision = project["task"]
    reviewer = dict(hub, member_id="r", session=project["members"]["r"]["session"])

    with chdir(folder / "A"):
        git("init", "--quiet", "--template=", "--initial-branch=demo", "--object-format=sha1")
        base = revision["base_sha"] = commit("Empty project")
        git("update-ref", "refs/heads/baseline", base)
        ledger = Ledger(registry, hub, create=True)
        ledger.receive(request, partner)
        for assignment in assignments:
            ledger.receive(assignment, hub)

        # Both writers wait while the Hub commits their outputs. Neither writer runs Git.
        ready = Barrier(3, timeout=20)

        def worker(job, selected, directory):
            task = job["task_id"]
            if task == "aggregate":
                (directory / "jobs.py").write_text(BROKEN, encoding="utf-8")
            else:
                (directory / "cases.json").write_text(json.dumps(CASES), encoding="utf-8")
            ready.wait()
            ready.wait()
            return dict(state="reported", target_sha=revision["target_sha"], artifact_ref=task,
                        evidence_ref="done-" + task, observed=PROFILES[job["recipient"]])

        with ThreadPoolExecutor(max_workers=1) as pool:
            batch = pool.submit(ledger.run_parallel, [a["dispatch_id"] for a in assignments],
                                {"s": worker, "t": worker})
            try:
                ready.wait()
                revision["target_sha"] = commit("First job filter and independent cases")
                ready.wait()
            except Exception:
                ready.abort()
                raise
            status = batch.result()
        if status["state"] != "reported":
            raise RuntimeError("missing task output")

        first, failures = inspect_candidate(base, spec, BROKEN)
        if len(failures) != 1 or failures[0]["case"] != "all-success" or failures[0]["output"] != '["A"]':
            raise RuntimeError("expected the all-success case to fail")
        previous = ledger.pin_review(rid, first, reviewer_id="r", additional_cost=0)
        ledger.receive_review(
            rid, reviewer, review_id=previous, snapshot=first, message_id="reject-1",
            verdict="reject", evidence_ref="first-review",
            findings=[dict(severity="high", reproduction_ref="all-success",
                           evidence_ref=first["evidence_ref"])],
        )

        Path("src/aggregate/jobs.py").write_text(PROGRAM, encoding="utf-8")
        revision["target_sha"] = commit("Return no failed IDs for successful jobs")
        current, failures = inspect_candidate(base, spec, PROGRAM)
        if failures:
            raise RuntimeError("corrected fixture failed")
        active = ledger.pin_review(rid, current, reviewer_id="r", additional_cost=0,
                                   previous_id=previous, fix_ref="fix-all-success")
        try:
            ledger.receive_review(rid, reviewer, review_id=previous, snapshot=first,
                                  message_id="late-1", verdict="pass",
                                  evidence_ref="late-proof", findings=[])
        except Refusal:
            pass
        ledger = Ledger(registry, hub)
        pending = ledger.review_history(rid)[-1]["state"] == "pending"
        recorded = any(e["message_id"] == "late-1" and e["evidence_ref"] == "late-proof"
                       for e in ledger.events(rid))
        if not pending or not recorded:
            raise RuntimeError("a late verdict must be recorded without approving the new review")
        ledger.receive_review(rid, reviewer, review_id=active, snapshot=current,
                              message_id="pass-2", verdict="pass",
                              evidence_ref="second-review", findings=[])
        for task in ledger.status(rid)["tasks"]:
            ledger.verify(task["dispatch_id"], artifact_ref=task["artifact_ref"],
                          target_sha=current["target_sha"], tests_ref=current["evidence_ref"],
                          review_ref=active)
        # Query the recorded result again, without granting permission to merge or push.
        ledger = Ledger(registry, hub)
        live = dict(
            base_sha=git("rev-parse", "refs/heads/baseline"),
            target_sha=git("rev-parse", "HEAD"),
            spec_ref=request["payload"]["spec_ref"],
            conditions_ref=digest(git("show", "HEAD:src/tests/cases.json")),
            evidence_ref=digest(Path("inbox", current["evidence_ref"]).read_text(encoding="utf-8")),
        )
        if change:
            live[change] = "f" * 40 if change.endswith("_sha") else "replaced"
        try:
            checked = ledger.check_integration(rid, partner, live, review_id=active)
            matched = checked["matched"]
            if checked["merge_authorized"] or checked["push_authorized"]:
                raise RuntimeError("unexpected authorization")
        except Refusal:
            if not change:
                raise
            matched = False
        ledger = Ledger(registry, hub)
        complete = ledger.status(rid)["complete"]
        reports = [m for m in ledger.outbox() if m["kind"] == "report"]
        if len(reports) != int(complete):
            raise RuntimeError("unexpected completion report")
        if matched != (change is None) or complete != matched:
            raise RuntimeError("failed to enforce the reviewed snapshot")
        return dict(request_id=rid, checked_cases=len(CASES), failed_case="all-success",
                    verdicts=[r["verdict"] for r in ledger.review_history(rid)],
                    pending_after_late_pass=pending, changed=change, matched=matched,
                    complete=complete, merge_authorized=False, push_authorized=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--change", choices=("base_sha", "target_sha", "spec_ref",
                                             "conditions_ref", "evidence_ref"))
    args = parser.parse_args()
    with TemporaryDirectory() as temp:
        print(json.dumps(run(Path(temp).resolve() / "demo", args.change)))
