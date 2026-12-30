"""新規の合成案件で依頼、並列委任、独立判定、報告を一度だけ実演する。"""

from contextlib import chdir
from datetime import UTC, datetime, timedelta
import hashlib
import json
from pathlib import Path
from threading import Barrier, BrokenBarrierError, Lock

from . import Ledger
from .demo_adapter import decide, inspect_revision, perform
from .demo_setup import FILES, REPO, acknowledge, assign, git, handoff, head, integrate, prepare, source
from .messages import authorize_scope, timestamp
from .validation import Deny, Hold, checked_path
from .worktrees import _preview, preview


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _save(folder, record):
    data = json.dumps(record, sort_keys=True, allow_nan=False).encode()
    ref = _digest(data)
    with (folder / "inbox" / ref).open("xb") as file:
        file.write(data)
    return ref


def _observations():
    # 専用の作業先。起動した子は回収済みで、未起動の担当にも稼働中の子はない。
    return {"src/" + name: dict(running=False, shared=False) for name in FILES}


def _changes(db, inbox, payload):
    """同一依頼で判定した二版の証拠を照合し、変更点と検査結果を要約する。"""
    initial, corrected = db.execute(
        "SELECT * FROM reviews WHERE request_id=? ORDER BY revision", (payload["request_id"],))
    if (initial["state"] != "reject" or corrected["state"] != "pass"
            or corrected["previous_id"] != initial["review_id"]
            or corrected["review_id"] != payload["review_id"]):
        raise Hold("review_mismatch", "demo.report")

    def describe(review):
        ref = review["evidence_ref"]
        data = checked_path(ref, "demo.evidence", {}, root=inbox, target=True).read_bytes()
        snapshot = json.loads(review["snapshot"])
        if _digest(data) != ref or ref != snapshot["evidence_ref"]:
            raise Hold("evidence_mismatch", "demo.report")
        evidence = json.loads(data)
        results = evidence["results"]
        case, = (r for r in results if r["case"] == "all-success")
        return dict(target_sha=snapshot["target_sha"], review_id=review["review_id"],
                    evidence_ref=ref, verdict=review["verdict"], checked_cases=len(results),
                    failed=evidence["failed"], all_success_output=json.loads(case["output"]),
                    failed_job_ids=evidence["failed_job_ids"])

    before, after = describe(initial), describe(corrected)
    return dict(initial=before, corrected=after, fix_ref=corrected["fix_ref"],
                defect="全ジョブが成功したときにも A を失敗一覧に含めていた。",
                correction="失敗がないときは空配列を返すように修正した。",
                failed_case=before["failed"][0], checked_cases=after["checked_cases"],
                failed_job_ids=after["failed_job_ids"])


class _DemoLedger(Ledger):
    def _reply(self, db, message, kind, payload):
        # 最後の成果を検証した取引内で、最終報告を一度だけ作る。
        if kind == "report":
            changes = _changes(db, Path(self.project["inbox"]), payload)
            areas = _preview(db, self.project, repository=REPO, observations=_observations())
            payload = dict(payload, changes=changes, decisions_needed=["merge", "push"], worktrees=areas)
        super()._reply(db, message, kind, payload)


def _channel(exchange, request_id, **context):
    if exchange is None:
        return None

    def send(stage, payload):
        return exchange(stage, dict(payload, request_id=request_id, **context))

    return send


def _parallel(ledger, assignments, exchange):
    """二人の子プロセスが重なった後で、Hub が両成果の統合先を確定する。"""
    root = Path(ledger.project["root"])
    records = {}
    errors = []
    lock = Lock()

    def integrate_all():
        # どちらの結果便にも同じ実コミットを結び付ける。起動順には依存しない。
        for task in assignments:
            commit = integrate(root, task, "Prepare " + FILES[task])
            records[task]["commit_sha"] = commit
            records[task]["evidence_ref"] = _save(root, records[task])
        ledger.project["task"]["target_sha"] = head(root / REPO)

    ready = Barrier(len(assignments), timeout=660)
    collected = Barrier(len(assignments), action=integrate_all, timeout=660)

    def worker(job, selected, directory):
        task = job["task_id"]
        try:
            ids = {key: job[key] for key in ("request_id", "dispatch_id", "run_id")}
            outcome = perform(task, directory, exchange=_channel(exchange, **ids), ready=ready.wait)
            with lock:
                records[task] = dict(outcome, **ids, task_id=task, artifact_ref=FILES[task])
            collected.wait()
            return dict(state="reported", target_sha=ledger.project["task"]["target_sha"],
                        artifact_ref=FILES[task], evidence_ref=records[task]["evidence_ref"])
        except Exception as error:
            # run_parallel は例外を結果不明として保全する。もう一方は合流を待ち続けない。
            with lock:
                errors.append(error)
            ready.abort()
            collected.abort()
            raise

    jobs = list(assignments.values())
    status = ledger.run_parallel([job["dispatch_id"] for job in jobs],
                                 {job["recipient"]: worker for job in jobs})
    if errors:
        cause = next((e for e in errors if not isinstance(e, BrokenBarrierError)), errors[0])
        if isinstance(cause, Hold):
            raise cause
        raise Hold("demo_worker_failed", "demo.batch") from cause
    reported = {task["task_id"] for task in status["tasks"] if task["state"] == "reported"}
    if reported != assignments.keys():
        raise Hold("missing_artifacts", "demo.batch")
    runs = [records[task] for task in assignments]
    overlap = (len(runs) == 2 and runs[0]["pid"] != runs[1]["pid"]
               and max(r["started_ns"] for r in runs) < min(r["finished_ns"] for r in runs))
    if len(runs) == 2 and not overlap:
        raise Hold("no_overlap", "demo.batch")
    return runs, overlap


def _inspect(folder, request):
    repo = folder / REPO
    base, target = head(repo, "refs/heads/main"), head(repo, "refs/heads/candidate")
    code = git(repo, "show", target + ":jobs.py")
    conditions = git(repo, "show", target + ":cases.json")
    diff = git(repo, "diff", "--no-ext-diff", base, target, "--")
    spec = request["payload"]["spec_ref"]
    snapshot, evidence = inspect_revision(code, conditions, diff, base_sha=base,
                                         target_sha=target, spec_ref=spec)
    if snapshot != dict(base_sha=base, target_sha=target, spec_ref=spec,
                        conditions_ref=_digest(conditions.encode()), evidence_ref=_save(folder, evidence)):
        raise Hold("evidence_mismatch", "demo.snapshot")
    return snapshot, evidence


def _late_pass(ledger, rid, reviewer, previous, first):
    """旧版の遅着を模擬。受信記録だけが残り、再判定は未了でなければならない。"""
    try:
        ledger.receive_review(rid, reviewer, review_id=previous, snapshot=first, message_id="late",
                              verdict="pass", evidence_ref=first["evidence_ref"], findings=[])
    except Deny as error:
        if error.args[0] != "stale_review":
            raise
    late = [event for event in ledger.events(rid) if event["message_id"] == "late"]
    if (len(late) != 1 or late[0]["reason"] != "stale_review" or late[0]["review_id"] != previous
            or late[0]["evidence_ref"] != first["evidence_ref"] or late[0]["verdict"] != "pass"
            or ledger.status(rid)["review_state"] != "pending"):
        raise Hold("stale_review_applied", "demo.review")
    return late[0]


def _correct(ledger, dispatch, previous, exchange):
    """初回の割当と同じ担当・範囲で指摘を直す。別の起動権は発行しない。"""
    rid, did = dispatch["request_id"], dispatch["dispatch_id"]
    status = ledger.status(rid)
    review = ledger.review_history(rid)[-1]
    if (status["withdrawn"] or status["hold_reason"] or review["review_id"] != previous
            or review["state"] != "reject" or review["revision"] >= review["max_revisions"]
            or ledger.clock() >= timestamp(dispatch["payload"]["deadline"])
            or not any(t["dispatch_id"] == did and t["state"] == "reported"
                       and t["task_id"] == "aggregate" for t in status["tasks"])):
        raise Hold("correction_unavailable", "demo.review")
    authorize_scope(ledger.registry, ledger.project_id, dispatch)
    root = Path(ledger.project["root"])
    context = dict(request_id=rid, dispatch_id=did, previous_id=previous)
    correction = perform("fix", root / dispatch["payload"]["scope_ref"],
                         exchange=_channel(exchange, **context))
    fix = integrate(root, "aggregate", "Return an empty array when every job succeeds")
    ledger.project["task"]["target_sha"] = head(root / REPO)
    return dict(correction, **context, commit_sha=fix)


def _review(ledger, request, dispatch, exchange):
    rid = request["request_id"]
    root = Path(ledger.project["root"])
    reviewer = source(ledger.project, "r")
    decisions = []

    def record(stage, review_id, snapshot, evidence):
        decision = decide(stage, snapshot, evidence,
                          exchange=_channel(exchange, rid, review_id=review_id))
        receipt = {k: decision[k] for k in ("verdict", "evidence_ref", "findings")}
        if receipt["evidence_ref"] != snapshot["evidence_ref"]:
            raise Hold("evidence_mismatch", "demo.review")
        ledger.receive_review(rid, reviewer, review_id=review_id, snapshot=snapshot,
                              message_id=stage, **receipt)
        decisions.append(dict(decision, request_id=rid, review_id=review_id, stage=stage))

    first, before = _inspect(root, request)
    failure = [row for row in before["results"] if not row["passed"]]
    if (len(failure) != 1 or failure[0]["case"] != "all-success"
            or failure[0]["output"] != '["A"]' or before["failed"] != ["all-success"]):
        raise Hold("unexpected_result", "demo.initial")
    previous = ledger.pin_review(rid, first, reviewer_id="r", additional_cost=0)
    record("review1", previous, first, before)
    correction = _correct(ledger, dispatch, previous, exchange)
    current, after = _inspect(root, request)
    if (after["failed"] or after["failed_job_ids"] != ["C", "B"]
            or first["conditions_ref"] != current["conditions_ref"]
            or len(after["results"]) != len(before["results"])):
        raise Hold("unexpected_result", "demo.corrected")
    active = ledger.pin_review(rid, current, reviewer_id="r", additional_cost=0,
                               previous_id=previous, fix_ref=correction["commit_sha"])
    late = _late_pass(ledger, rid, reviewer, previous, first)
    record("review2", active, current, after)
    for task in ledger.status(rid)["tasks"]:
        ledger.verify(task["dispatch_id"], artifact_ref=task["artifact_ref"],
                      target_sha=current["target_sha"], tests_ref=current["evidence_ref"],
                      review_ref=active)

    # Thinking Partner は Hub のメモリ上の値を流用せず、原便と実ファイルから再照合する。
    repo = root / REPO
    original = json.loads((root / "request.json").read_bytes())
    target = head(repo, "refs/heads/candidate")
    live = dict(base_sha=head(repo, "refs/heads/main"), target_sha=target,
                spec_ref=original["payload"]["spec_ref"],
                conditions_ref=_digest(git(repo, "show", target + ":cases.json").encode()),
                evidence_ref=_digest((root / "inbox" / current["evidence_ref"]).read_bytes()))
    checked = ledger.check_integration(rid, source(ledger.project, "p"), live, review_id=active)
    return dict(checked, decisions=decisions, fix=correction,
                late=late, pending_after_late_pass=True, checked_cases=len(after["results"]),
                failed_case=failure[0]["case"], failed_job_ids=after["failed_job_ids"])


def _summary(ledger, rid, pending, runs, overlap, timeline, inspection):
    status = ledger.progress(rid)
    reports = [message for message in ledger.outbox() if message["kind"] == "report"]
    if (len(reports) != int(not pending) or status["complete"] == pending
            or status["uncollected"] != (["aggregate"] if pending else [])
            or any(report["request_id"] != rid for report in reports)):
        raise Hold("incomplete_ledger", "demo.report")
    if pending:
        changes, needed = None, ["confirm_execution"]
        areas = preview(ledger, repository=REPO, observations=_observations())
    else:
        body = reports[0]["payload"]
        changes, needed, areas = body["changes"], body["decisions_needed"], body["worktrees"]
    candidates = [item["path"] for item in areas["candidates"]]
    protected = {item["path"]: item["reasons"] for item in areas["protected"]}
    history = ledger.review_history(rid)
    claims = [event["dispatch_id"] for event in ledger.events(rid) if event["action"] == "starting"]
    launches = {task["task_id"]: claims.count(task["dispatch_id"]) for task in status["tasks"]}
    if launches != {"aggregate": int(not pending), "tests": 1}:
        raise Hold("unexpected_launch", "demo.tasks")
    return dict(status, pending=pending, timeline=timeline, runs=runs, overlap=overlap,
                launches=launches, reviews=history, verdicts=[r["verdict"] for r in history],
                reports=len(reports), report=reports[0] if reports else None,
                worktrees=areas, candidates=candidates, protected=protected,
                changes=changes, decisions_needed=needed,
                **inspection)


def run(folder: Path, *, pending=False, exchange=None) -> dict:
    """絶対パスの新規案件だけで実行する。プロセスの作業場所はデモ専用とする。"""
    if not isinstance(folder, Path) or type(pending) is not bool or (
            exchange is not None and not callable(exchange)):
        raise Hold("invalid_input", "demo")
    now = start = datetime.now(UTC).replace(microsecond=0)
    registry, hub, request = prepare(folder, start)
    rid = request["request_id"]
    timeline = []

    def clock():
        return now if pending else datetime.now(UTC)

    def observe(seconds):
        nonlocal now
        now = start + timedelta(seconds=seconds)
        state = ledger.progress(rid)
        task = next(t for t in state["tasks"] if t["task_id"] == "aggregate")
        timeline.append(dict(request_id=rid, seconds=seconds, hub=ledger.hub["member_id"],
                             first_sent_at=task["first_sent_at"], ack_at=task["ack_at"],
                             reconcile_started_at=task["reconcile_started_at"],
                             investigating=task["investigating"], escalated=task["escalated"],
                             uncollected=state["uncollected"], exceptions=state["exceptions"]))

    with chdir(folder):
        ledger = _DemoLedger(registry, hub, create=True, clock=clock)
        assignments = assign(ledger, request)
        acknowledge(ledger, assignments["tests"], now)
        if pending:
            observe(59)
            observe(60)
            now = start + timedelta(seconds=90)
            ledger = handoff(ledger)
            runs, overlap = _parallel(ledger, {"tests": assignments["tests"]}, exchange)
            observe(659)
            now = start + timedelta(seconds=660)
            ledger = Ledger(registry, ledger.hub, clock=clock)
            observe(660)
            inspection = dict(matched=False, merge_authorized=False, push_authorized=False,
                              checked_cases=0, failed_job_ids=None, decisions=[])
        else:
            acknowledge(ledger, assignments["aggregate"], now)
            runs, overlap = _parallel(ledger, assignments, exchange)
            inspection = _review(ledger, request, assignments["aggregate"], exchange)
        ledger = Ledger(registry, ledger.hub, clock=clock)
        for name, data in (("registry", registry), ("hub", ledger.hub)):
            with (folder / f"{name}.json").open("x", encoding="utf-8") as file:
                json.dump(data, file)
        return _summary(ledger, rid, pending, runs, overlap, timeline, inspection)
