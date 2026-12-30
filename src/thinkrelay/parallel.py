"""同一ホスト上の信頼済みの関数へ割り当て、結果と観測を個別に照合する。"""

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from .messages import encode
from .profiles import observe_profile, select_profile
from .storage import one, profile_for, record_profile
from .validation import Deny, Hold, Refusal, identifier, overlap


def _available(db, project, dispatch):
    # 他の依頼、撤回済みの実行、開始が確認できない試行とも競合し得る。
    active = db.execute("""SELECT d.owner_session, d.body FROM dispatches d
                           JOIN tasks t ON t.dispatch_id=d.id
                           WHERE t.state IN ('starting','running','unknown','reported')
                           AND d.id != ?""",
                        (dispatch["dispatch_id"],))
    session = project["members"][dispatch["recipient"]]["session"]
    area = Path(dispatch["payload"]["scope_ref"])
    for other_session, body in active:
        other = Path(json.loads(body)["payload"]["scope_ref"])
        if session == other_session or overlap(area, other):
            raise Hold("worker_busy", "ledger.tasks")


def choose(db, project, dispatch):
    config = project["parallel"]
    capabilities = config["capabilities"].get(dispatch["recipient"], [])
    selection = None
    try:
        # 同じ許可参照で役割既定値や必須観測条件を途中から弱められない。
        stored = one(db, "SELECT policy FROM requests WHERE id=?", dispatch["request_id"])[0]
        if stored != encode(config["policy"]):
            raise Hold("changed_policy", "registry.parallel.policy")
        selection = select_profile(config["policy"], capabilities,
                                   role="spoke", task_id=dispatch["task_id"])
        _available(db, project, dispatch)
        return selection
    except Hold as error:
        if not hasattr(error, "profile"):
            error.profile = dict(selection or {}, selected=None, additional_cost=None,
                                 selection_reason=error.args[0])
        raise


def require_observation(db, project, did):
    if "parallel" in project:
        profile = profile_for(db, did)
        if not profile or profile.get("observation_status") not in ("matched", "unknown"):
            raise Hold("unconfirmed_profile", "ledger.profiles")


def _batch(ledger, ids, workers):
    if (not isinstance(ids, (list, tuple)) or not ids or not all(map(identifier, ids))
            or len(ids) != len(set(ids)) or not isinstance(workers, dict)):
        raise Hold("invalid_batch", "dispatch_ids")
    requests = set()
    with ledger._transaction() as db:
        if "parallel" not in ledger.project:
            raise Hold("wrong_launch_mode", "registry.parallel")
        for did in ids:
            row = one(db, """SELECT t.request_id, d.body FROM tasks t
                             JOIN dispatches d ON t.dispatch_id=d.id WHERE d.id=?""", did)
            requests.add(row["request_id"])
            owner = json.loads(row["body"])["recipient"]
            if not callable(workers.get(owner)):
                raise Hold("worker_missing", "workers")
    if len(requests) != 1:
        raise Deny("mixed_requests", "dispatch_ids")
    return requests.pop()


def _collect(ledger, dispatch, run_id, outcome):
    did = dispatch["dispatch_id"]
    rid = dispatch["request_id"]
    with ledger._transaction(rid, did) as db:
        profile = profile_for(db, did)
        observation = observe_profile(profile, outcome.get("observed"))
        record_profile(db, did, dict(profile, **observation))
        task = one(db, "SELECT state,run_id FROM tasks WHERE dispatch_id=?", did)
        if task["state"] != "running" or task["run_id"] != run_id:
            raise Hold("unconfirmed_run", "ledger.tasks")
        evidence = outcome.get("evidence_ref")
        state = outcome.get("state")
        reason = None
        if observation["observation_status"] in ("unverified", "mismatch"):
            reason = "unconfirmed_profile"
        elif not identifier(evidence) or state not in ("reported", "failed"):
            reason = "unconfirmed_result"
        if reason:
            db.execute("UPDATE tasks SET state='unknown', hold_reason=? WHERE dispatch_id=?",
                       (reason, did))
            ledger._event(db, "unknown", rid, did,
                          evidence=evidence if identifier(evidence) else None, reason=reason)
            return
        if state == "failed":
            ledger._reconcile(db, did, "failed", evidence)
            return
        session = one(db, "SELECT owner_session FROM dispatches WHERE id=?", did)[0]

    # 実行先の戻り値だけで検証済みにせず、通常の終了便と同じ照合を行う。
    owner = dispatch["recipient"]
    source = dict(schema_version=1, project_id=ledger.project_id, member_id=owner,
                  session=session, generation=dispatch["owner_generation"])
    payload = dict(run_id=run_id, evidence_ref=evidence, target_sha=outcome.get("target_sha"),
                   artifact_ref=outcome.get("artifact_ref"))
    result = dict(dispatch, kind="result", message_id=uuid4().hex, sent_at=ledger._time(),
                  reply_to=dispatch["message_id"], sender=owner, recipient=dispatch["sender"],
                  payload=payload)
    ledger.receive(result, source)


def run_batch(ledger, dispatch_ids, workers):
    rid = _batch(ledger, dispatch_ids, workers)
    pending = {}
    with ThreadPoolExecutor(max_workers=len(dispatch_ids)) as pool:
        def launch(dispatch, selected, run_id):
            # SQLite の確定を待つ他の担当を長く止めない。待機は全引き渡し後。
            area = Path(ledger.project["root"]) / dispatch["payload"]["scope_ref"]
            worker = workers[dispatch["recipient"]]
            invocation = dict(deepcopy(dispatch), run_id=run_id)
            future = pool.submit(worker, invocation, selected.copy(), area)
            pending[future] = dispatch, run_id
            return run_id

        for did in dispatch_ids:
            try:
                ledger._start(did, launch, 0, True)
            except Refusal:
                # 競合した試行を再送せず、独立した担当の起動・回収は続ける。
                continue
        for future in as_completed(pending):
            dispatch, run_id = pending[future]
            try:
                result = future.result()
            except Exception:
                result = None
            try:
                _collect(ledger, dispatch, run_id, result if isinstance(result, dict) else {})
            except Refusal:
                ledger._unknown(dispatch["dispatch_id"])
    return ledger.status(rid)
