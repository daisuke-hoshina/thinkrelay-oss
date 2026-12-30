"""Exercise the actual ledger against a small, local CPU check. No command comes from input."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from .continuity import process
from .emergency import emergency_stop
from .governance import Governance
from .ledger import Ledger
from .validation import Hold, Refusal


def _source(name, project_id="demo"):
    return dict(schema_version=1, project_id=project_id, member_id=name, generation=1,
                session="demo-" + name)


def _member(name, role, **grants):
    return dict(product="local", role=role, generation=1, session="demo-" + name, grants=grants)


def _registry(root, project_id="demo"):
    for name in ("store", "inbox", "src"):
        (root / name).mkdir(mode=0o700)
    project = dict(
        root=str(root), store=str(root / "store"), inbox=str(root / "inbox"),
        members=dict(
            p=_member("p", "thinking_partner", request="inbox", read_report="inbox", approve="inbox"),
            h=_member("h", "hub", update="store", assign="store", execute="store"),
            s=_member("s", "spoke", edit="src", submit="inbox"),
        ),
        task=dict(owner="s", generation=1, implementers=["demo-s"],
                  base_sha="a" * 40, target_sha="b" * 40),
        startup=dict(complete=True, hooks=[]),
    )
    return dict(schema_version=1, projects={project_id: project})


def _check(ok):
    if not ok:
        raise Hold("unexpected_demo_outcome", "governance-demo")


def _blocked(operation, *args):
    try:
        operation(*args)
    except Refusal as error:
        return error.args[0]
    raise Hold("unexpected_permission", "governance-demo")


@contextmanager
def _example(root, now=None):
    root.mkdir(mode=0o700)
    # The CLI owns the process. Finish both threads before restoring its directory.
    with chdir(root):
        yield _Example(root, now)


class _Example:
    """Each scenario starts with a separate request, clock, approval and budget."""

    def __init__(self, root, now=None):
        self.root = root
        self.registry = _registry(root)
        self.now = now or datetime(2030, 1, 1, tzinfo=UTC)
        stamp = "%Y-%m-%dT%H:%M:%SZ"
        self.ledger = self.connect(create=True)
        self.gate = Governance(self.ledger)
        self.partner = _source("p")
        self.ledger.receive(dict(
            schema_version=1, project_id="demo", request_id="request", message_id="message",
            kind="request", sender="p", recipient="h", reply_to=None, sent_at=self.now.strftime(stamp),
            payload=dict(scope_ref="src", task_ids=["check"], review_required=False,
                         goal_ref="cpu-check", criteria_ref="count", exclusions_ref="offline",
                         policy_ref="local", spec_ref="fixture",
                         deadline=(self.now + timedelta(hours=2)).strftime(stamp)),
        ), self.partner)
        scope = dict(project_id="demo", request_id="request", task_id="check",
                     target="local", operation="check", data_ref="sample", input_ref="v1")
        self.decision = dict(scope, decision_id="D1", source_ref="human-1", kind="approved",
                             actor="h", cases=["one", "two"], limit=1, budget=10, max_cost=10,
                             expires_at=(self.now + timedelta(hours=1)).strftime(stamp),
                             stop_rule="finish_inflight")
        self.job = dict(scope, case="one", attempt=1, cost=10)
        self.receipts = []

    def connect(self, *, create=False):
        return Ledger(self.registry, _source("h"), create=create, clock=lambda: self.now)

    def reserve(self):
        self.gate.record(self.partner, self.decision)
        return self.gate.reserve("D1", self.job)["run_id"]

    def launch(self, run_id, job):
        _check(job == self.job)
        values = [n * n for n in range(1, 5)]
        receipt = dict(run_id=run_id, external_id="cpu-" + run_id, evidence_ref="check-1",
                       exit_code=0, artifact_ref="squares", expected_count=4,
                       actual_count=len(values), checked=values == [1, 4, 9, 16], cost=10)
        self.receipts.append(receipt)
        return receipt


def _race(example):
    example.gate.record(example.partner, example.decision)
    store = example.root / "continuity"
    store.mkdir(mode=0o700)

    def current():
        # Only the two stable endpoints of this single-run fixture are sampled.
        # The repository is synthetic. Consumption comes from the real ledger.
        row = example.gate.status("D1")
        verified = any(run["state"] == "verified" for run in row["runs"])
        return dict(head="b" * 40, dirty="0" * 64, task_ref="check", decision_ref="D1",
                    decision_version=1, allowed=row["limit"], revoked=row["revoked"],
                    run_version=1 + row["used"], used=row["used"],
                    completion_ref="check-1" if verified else None, pending=[], context_refs=[])

    boundary = dict(store=store, sequence=1, boundary_id="compact", read=current,
                    clock=lambda: example.now, ttl_seconds=60,
                    binding=dict(product="codex", project_id="demo", repo_id="sample",
                                 worktree_id="main", session_id="synthetic"))
    _check(process(stage="pre", **boundary)["status"] == "saved")
    run_id = example.gate.reserve("D1", example.job)["run_id"]
    barrier = Barrier(2, timeout=10)

    def start():
        gate = Governance(example.connect())
        barrier.wait()
        try:
            return gate.execute(run_id, example.launch)["state"]
        except Refusal:
            return "blocked"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(start) for _ in range(2)]
        outcomes = sorted(task.result() for task in results)
    example.gate.record(example.partner, example.decision)
    status = example.gate.status("D1")
    _check(outcomes == ["blocked", "verified"] and len(example.receipts) == 1)
    _check(status["used"] == 1 and status["remaining"] == 0 and status["spent"] == 10)
    resumed = process(stage="unattended", **boundary)
    _check(resumed["reason"] == "run_updated" and resumed["current"]["remaining"] == 0
           and resumed["current"]["completion_ref"] == "check-1" and not resumed["execution_candidates"])
    _check(not process(stage="resume", **boundary)["notify"])
    return dict(launches=1, outcomes=outcomes, used=status["used"], remaining=status["remaining"],
                spent=status["spent"], resume_reason=resumed["reason"])


def _lost(example):
    run_id = example.reserve()

    def lose_reply(key, job):
        example.launch(key, job)
        raise TimeoutError

    result = example.gate.execute(run_id, lose_reply)
    gate = Governance(example.connect())
    before = gate.status("D1")
    _check(result["state"] == before["runs"][0]["state"] == "unknown")
    _check(before["used"] == 1 and before["remaining"] == 0 and before["spent"] == 10)
    blocked = _blocked(gate.execute, run_id, example.launch)
    _check(len(example.receipts) == 1)
    gate.reconcile(run_id, example.receipts[0])
    after = gate.status("D1")
    _check(after["runs"][0]["state"] == "verified" and after["used"] == 1)
    return dict(launches=1, before="unknown", retry_blocked=blocked, after="verified",
                remaining=after["remaining"])


def _dispute(example):
    # Two jobs fit the original budget. The late observation makes it unsafe
    # to start the second one, even though its reservation already exists.
    example.decision.update(limit=2, budget=20)
    first = example.reserve()
    second = example.gate.reserve("D1", dict(example.job, case="two"))["run_id"]
    _check(example.gate.execute(first, example.launch)["state"] == "verified")
    _blocked(example.gate.reconcile, first, dict(example.receipts[0], cost=11))
    gate = Governance(example.connect())
    view = gate.status("D1")
    _check(view["hold_reason"] and view["used"] == 1)
    blocked = _blocked(gate.execute, second, example.launch)
    _check(len(example.receipts) == 1)
    return dict(launches=len(example.receipts), hold_reason=view["hold_reason"], blocked=blocked)


def run():
    with TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        with _example(root / "race") as case:
            race = _race(case)
        with _example(root / "lost") as case:
            lost = _lost(case)
        with _example(root / "dispute") as case:
            dispute = _dispute(case)
        blocked = {}
        for name in ("revoked", "expired", "emergency_stop"):
            with _example(root / name) as example:
                run_id = example.reserve()
                if name == "revoked":
                    example.gate.revoke(example.partner, "D1", "withdrawal")
                elif name == "expired":
                    example.now += timedelta(hours=1)
                else:
                    emergency_stop(example.root / "store", "demo")
                blocked[name] = _blocked(example.gate.execute, run_id, example.launch)
                _check(not example.receipts)

        with _example(root / "limits") as example:
            example.decision.update(limit=2)
            example.gate.record(example.partner, example.decision)
            blocked["wrong_target"] = _blocked(example.gate.reserve, "D1", dict(example.job, target="other"))
            example.gate.reserve("D1", example.job)
            blocked["budget"] = _blocked(example.gate.reserve, "D1", dict(example.job, case="two"))
            _check(example.gate.status("D1")["reserved_cost"] == 10)
        return dict(synthetic=True, race=race, lost_reply=lost, disputed_cost=dispute, blocked=blocked,
                    unexpected_launches=0)
