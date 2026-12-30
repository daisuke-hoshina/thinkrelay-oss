"""M02-C: two cooperating synthetic adapters, with no external providers."""

import argparse
import json
from contextlib import chdir
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import monotonic_ns

from prepare_demo import prepare
from thinkrelay import Ledger

PROFILES = {
    "s": {"vendor": "demo-a", "model": "builder", "effort": "high"},
    "t": {"vendor": "demo-b", "model": "checker", "effort": "medium"},
}
JOBS = [
    {"job_id": "C", "status": "failed"},
    {"job_id": "A", "status": "success"},
    {"job_id": "B", "status": "failed"},
]


def rule(member, reason):
    return dict(requested=PROFILES[member].copy(), alternatives=[],
                require_observation=True, reason=reason)


def setup(folder):
    """Only the temporary fixture is modified. Each Spoke has one directory."""
    prepare(folder)

    def load(name):
        return json.loads((folder / f"{name}.json").read_text(encoding="utf-8"))

    registry = load("registry")
    project = registry["projects"]["A"]
    members = project["members"]
    members["t"] = deepcopy(members["s"])
    members["t"].update(session="A-t", generation=3)
    project["task"]["implementers"].append("A-t")
    owners = {"aggregate": "s", "tests": "t"}
    project["parallel"] = {
        "owners": owners,
        "policy": {
            "roles": {"spoke": rule("s", "Implement aggregation")},
            "tasks": {"tests": rule("t", "Prepare independent expectations")},
        },
        "capabilities": {
            key: [dict(profile, selectable=True, observable=True, additional_cost=0)]
            for key, profile in PROFILES.items()
        },
    }
    for task_id, key in owners.items():
        scope = f"src/{task_id}"
        members[key]["grants"]["edit"] = scope
        (folder / "A" / scope).mkdir()
    request = load("request")
    request["payload"].update(task_ids=list(owners), review_required=False)
    tasks = []
    for task_id, key in owners.items():
        message = load("dispatch")
        message.update(task_id=task_id, dispatch_id=f"d-{task_id}", recipient=key,
                       owner_generation=members[key]["generation"], message_id=f"assign-{task_id}")
        message["payload"]["scope_ref"] = members[key]["grants"]["edit"]
        tasks.append(message)
    return registry, load("hub"), load("partner"), request, tasks


def run(folder, scenario):
    registry, hub, partner, request, dispatches = setup(folder)
    rendezvous = Barrier(2, timeout=10)
    intervals = {}

    def work(dispatch, selected, directory):
        task = dispatch["task_id"]
        # Only these fake workers know what they actually ran.
        observed = PROFILES[dispatch["recipient"]].copy()
        if selected != observed:
            raise ValueError("unexpected profile")
        started = monotonic_ns()
        rendezvous.wait()
        payload = dict(observed=observed, evidence_ref=f"done-{task}")
        if task == "tests" and scenario == "failure":
            result = dict(payload, state="failed")
        else:
            missing = task == "tests" and scenario == "missing"
            if not missing:
                ids = ([job["job_id"] for job in JOBS if job["status"] == "failed"]
                       if task == "aggregate" else ["C", "B"])
                with (directory / "ids.json").open("x", encoding="utf-8") as out:
                    json.dump(ids, out)
            result = dict(payload, state="reported", artifact_ref=None if missing else task,
                          target_sha=registry["projects"]["A"]["task"]["target_sha"])
        intervals[task] = (started, monotonic_ns())
        return result

    with chdir(folder / "A"):
        ledger = Ledger(registry, hub, create=True)
        ledger.receive(request, partner)
        for dispatch in dispatches:
            ledger.receive(dispatch, hub)
        ledger.run_parallel([m["dispatch_id"] for m in dispatches], {"s": work, "t": work})
        # Re-open the same ledger. A completed callback alone does not imply verification.
        ledger = Ledger(registry, hub)
        rid = request["request_id"]
        if set(intervals) != {"aggregate", "tests"}:
            raise RuntimeError("both workers must run")
        overlap = min(end for _, end in intervals.values()) > max(start for start, _ in intervals.values())
        if not overlap:
            raise RuntimeError("workers did not overlap")
        ids = json.loads(Path("src/aggregate/ids.json").read_text(encoding="utf-8"))
        if scenario == "success":
            expected = json.loads(Path("src/tests/ids.json").read_text(encoding="utf-8"))
            if ids != expected:
                raise ValueError("aggregate and expected IDs differ")
            for task in ledger.status(rid)["tasks"]:
                ledger.verify(task["dispatch_id"], artifact_ref=task["artifact_ref"],
                              target_sha=task["target_sha"], tests_ref="ids-match")
        status = ledger.status(rid)
        return dict(scenario=scenario, overlap=overlap, complete=status["complete"],
                    failed_job_ids=ids, tasks={
                        task["task_id"]: dict(state=task["state"], collected=bool(task["artifact_ref"]),
                                              profile=task["profile"])
                        for task in status["tasks"]
                    })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=("success", "failure", "missing"), default="success")
    args = parser.parse_args()
    with TemporaryDirectory() as temp:
        print(json.dumps(run(Path(temp).resolve() / "demo", args.scenario)))
