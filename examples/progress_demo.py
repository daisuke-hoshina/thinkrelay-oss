"""Exercise delayed acknowledgement, a Hub change and a read-only worktree preview."""

import argparse
from contextlib import chdir
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from parallel_demo import JOBS, PROFILES, setup
from review_demo import git
from thinkrelay import Ledger
from thinkrelay.worktrees import preview, register


def prepare_repository(task):
    repo = Path("repo")
    repo.mkdir()
    with chdir(repo):
        git("init", "--quiet", "--template=", "--initial-branch=main", "--object-format=sha1")
        git("commit", "--quiet", "--allow-empty", "-m", "Baseline")
        task["base_sha"] = git("rev-parse", "HEAD")
        Path("jobs.json").write_text(json.dumps(JOBS), encoding="utf-8")
        Path(".gitignore").write_text("scratch.log\n", encoding="utf-8")
        git("add", "--", "jobs.json", ".gitignore")
        git("commit", "--quiet", "-m", "Synthetic inputs")
        task["target_sha"] = git("rev-parse", "HEAD")


def acknowledge(ledger, dispatch, when):
    member = dispatch["recipient"]
    record = ledger.project["members"][member]
    sender = dict(schema_version=1, member_id=member, project_id=dispatch["project_id"],
                  session=record["session"], generation=record["generation"])
    message = dict(dispatch, kind="ack", sender=member, recipient=ledger.hub["member_id"],
                   message_id="ack-" + member, reply_to=dispatch["message_id"], payload={},
                   sent_at=when.strftime("%Y-%m-%dT%H:%M:%SZ"))
    ledger.receive(message, sender)


def run(folder, *, pending=False):
    registry, hub, partner, request, assignments = setup(folder)
    project = registry["projects"]["A"]
    rid = request["request_id"]
    start = datetime.fromisoformat(request["sent_at"])
    now = start
    runs = []
    observations = {}
    timeline = []

    def clock():
        return now

    def work(dispatch, selected, directory):
        name = dispatch["task_id"]
        runs.append(name)
        data = json.loads((directory / "checkout/jobs.json").read_text(encoding="utf-8"))
        ids = ([row["job_id"] for row in data if row["status"] == "failed"]
               if name == "aggregate" else ["C", "B"])
        with (directory / "ids.json").open("x", encoding="utf-8") as result:
            json.dump(ids, result)
        return dict(state="reported", observed=PROFILES[dispatch["recipient"]],
                    artifact_ref=name, evidence_ref="done-" + name,
                    target_sha=project["task"]["target_sha"])

    def finish(dispatch):
        name, did = dispatch["task_id"], dispatch["dispatch_id"]
        ledger.run_parallel([did], {dispatch["recipient"]: work})
        ids = json.loads(Path("src", name, "ids.json").read_text(encoding="utf-8"))
        if ids != ["C", "B"]:
            raise ValueError("unexpected failed jobs")
        ledger.verify(did, artifact_ref=name, target_sha=project["task"]["target_sha"],
                      tests_ref="expected-ids")

    def observe(seconds):
        nonlocal now
        now = start + timedelta(seconds=seconds)
        state = ledger.progress(rid)
        task = next(item for item in state["tasks"] if item["task_id"] == "aggregate")
        timeline.append(dict(seconds=seconds, investigating=task["investigating"],
                             escalated=task["escalated"], uncollected=state["uncollected"],
                             exceptions=state["exceptions"]))

    with chdir(folder / "A"):
        prepare_repository(project["task"])
        ledger = Ledger(registry, hub, create=True, clock=clock)
        ledger.receive(request, partner)
        for dispatch in assignments:
            ledger.receive(dispatch, hub)
            path = dispatch["payload"]["scope_ref"] + "/checkout"
            git("-C", "repo", "worktree", "add", "--quiet", "--detach", "../" + path, "HEAD")
            register(ledger, repository="repo", path=path, dispatch_id=dispatch["dispatch_id"],
                     purpose=dispatch["task_id"], artifact_ref=dispatch["task_id"],
                     retention="temporary", integration_ref="refs/heads/main", shared=False)
            observations[path] = dict(running=False, shared=False)
        aggregate, tests = assignments
        acknowledge(ledger, tests, now)
        observe(59)
        observe(60)

        # Replace the Hub while the original acknowledgement is outstanding.
        now = start + timedelta(seconds=90)
        members = project["members"]
        members["next"] = dict(members.pop("h"), session="A-next", generation=2)
        successor = dict(hub, member_id="next", session="A-next", generation=2)
        ledger = Ledger(registry, successor, clock=clock)
        finish(tests)
        Path("src/tests/checkout/scratch.log").write_text("keep this file\n", encoding="utf-8")
        observe(659)
        ledger = Ledger(registry, successor, clock=clock)
        observe(660)
        if not pending:
            # The local adapter is the sole launcher. No call has been made for this assignment.
            if "aggregate" in runs:
                raise RuntimeError("unexpected earlier invocation")
            now += timedelta(seconds=1)
            acknowledge(ledger, aggregate, now)
            finish(aggregate)

        ledger = Ledger(registry, successor, clock=clock)
        status = ledger.progress(rid)
        reports = [m for m in ledger.outbox() if m["kind"] == "report"]
        areas = preview(ledger, repository="repo", observations=observations)
        return dict(request_id=rid, timeline=timeline, runs=runs, complete=status["complete"],
                    uncollected=status["uncollected"], reports=len(reports),
                    candidates=[item["path"] for item in areas["candidates"]],
                    protected={item["path"]: item["reasons"] for item in areas["protected"]})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pending", action="store_true", help="leave the first task unresolved")
    args = parser.parse_args()
    with TemporaryDirectory() as temp:
        print(json.dumps(run(Path(temp).resolve() / "demo", pending=args.pending)))
