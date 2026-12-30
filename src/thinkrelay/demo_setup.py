"""協働デモ専用の新しい合成案件。Git の外部設定や開発台帳は参照しない。"""

from datetime import timedelta
import json
from pathlib import Path
import subprocess
from uuid import uuid4

from . import Ledger
from .validation import Hold, checked_path
from .worktrees import register


FILES = {"aggregate": "jobs.py", "tests": "cases.json"}
REPO = "src/repo"


def git(directory, *args):
    # Git に渡す操作・名前はデモ内の固定値と自分で作ったコミットだけ。
    env = dict(PATH="/usr/bin:/bin", LC_ALL="C.UTF-8", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_ATTR_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="",
               GIT_TERMINAL_PROMPT="0", GIT_CEILING_DIRECTORIES=str(directory.parent))
    command = ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Demo",
               "-c", "user.email=demo@example.invalid", "-c", "gc.auto=0", *args]
    try:
        process = subprocess.run(command, cwd=directory, env=env, capture_output=True,
                                 stdin=subprocess.DEVNULL, check=True, timeout=15)
        return process.stdout.decode("utf-8")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise Hold("git_unavailable", "demo.repository") from None


def head(directory, ref="HEAD"):
    return git(directory, "rev-parse", "--verify", ref).strip()


def integrate(root, task, label):
    """担当のコミットを検査用ブランチだけに取り込む。main は基点のまま。"""
    tree = root / "src" / task
    git(tree, "add", "--", FILES[task])
    git(tree, "commit", "-q", "-m", label)
    commit = head(tree)
    git(root / REPO, "merge", "--no-ff", "--quiet", "-m", "Inspect " + label, commit)
    return commit


def _member(name, role, generation=1, **grants):
    return dict(role=role, product="demo", session="demo-" + name,
                generation=generation, grants=grants)


def source(project, name):
    member = project["members"][name]
    return dict(schema_version=1, project_id="demo", member_id=name,
                generation=member["generation"], session=member["session"])


def _project(folder):
    repo = folder / REPO
    git(repo, "init", "-q", "--template=", "--initial-branch=main", "--object-format=sha1")
    git(repo, "commit", "-q", "--allow-empty", "-m", "Baseline")
    base = head(repo)
    git(repo, "switch", "-q", "-c", "candidate")
    # 登録には基点と別の対象が必要。成果回収前にも実在するコミットを使う。
    git(repo, "commit", "-q", "--allow-empty", "-m", "Start inspection branch")
    members = {
        "p": _member("p", "thinking_partner", request="inbox", read_report="inbox"),
        "h": _member("h", "hub", assign="store", update="store"),
        "s": _member("s", "spoke", edit="src/aggregate", submit="inbox"),
        "t": _member("t", "spoke", edit="src/tests", submit="inbox"),
        "r": _member("r", "reviewer", inspect="src", review="inbox"),
    }
    owners = dict(aggregate="s", tests="t")
    # 選択はローカルのデモ用。観測していないモデルや effort は unknown のまま。
    profile = dict(vendor="local", model="demo", effort="default")
    rule = dict(requested=profile, alternatives=[], require_observation=False,
                reason="Use the local demonstration adapter")
    capability = dict(profile, selectable=True, observable=False, additional_cost=0)
    parallel = dict(owners=owners, policy=dict(roles=dict(spoke=rule), tasks={}),
                    capabilities={owner: [capability] for owner in owners.values()})
    task = dict(owner="s", generation=1, base_sha=base, target_sha=head(repo),
                implementers=[members[owner]["session"] for owner in owners.values()])
    return dict(root=str(folder), store=str(folder / "store"), inbox=str(folder / "inbox"),
                members=members, task=task, startup=dict(complete=True, hooks=[]), parallel=parallel)


def prepare(folder: Path, now):
    if (not folder.is_absolute() or ".." in folder.parts or folder.anchor != "/"
            or not str(folder).isprintable()):
        raise Hold("unsafe_path", "demo.folder")
    checked_path(str(folder.parent), "demo.parent", {})
    folder.mkdir(mode=0o700)
    for subdir in ("inbox", "store", "src", REPO, "src/aggregate", "src/tests"):
        (folder / subdir).mkdir(mode=0o700)
    project = _project(folder)
    registry = dict(schema_version=1, projects=dict(demo=project))
    hub = source(project, "h")
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    common = dict(schema_version=1, project_id="demo", request_id="demo-" + uuid4().hex,
                  sent_at=now.strftime(fmt))
    refs = dict(spec_ref="jobs-v1", policy_ref="local-only", scope_ref="src",
                deadline=(now + timedelta(hours=1)).strftime(fmt))
    request = dict(common, kind="request", sender="p", recipient="h", message_id="request",
                   reply_to=None, payload=dict(refs, goal_ref="failed-job-ids", exclusions_ref="no-push",
                                               criteria_ref="job-cases", task_ids=list(FILES),
                                               review_required=True))
    with (folder / "request.json").open("x", encoding="utf-8") as file:
        json.dump(request, file)
    return registry, hub, request


def assign(ledger, request):
    project = ledger.project
    root = Path(project["root"])
    ledger.receive(request, source(project, "p"))
    assignments = {}
    scope = request["payload"]
    for task, owner in project["parallel"]["owners"].items():
        path = project["members"][owner]["grants"]["edit"]
        payload = dict(scope_ref=path, depends_on=[], spec_ref=scope["spec_ref"],
                       policy_ref=scope["policy_ref"], deadline=scope["deadline"])
        dispatch = dict(request, kind="dispatch", sender="h", recipient=owner, reply_to="request",
                        message_id="assign-" + task, task_id=task, dispatch_id="d-" + task,
                        attempt=1, owner_generation=1, payload=payload)
        ledger.receive(dispatch, ledger.hub)
        git(root / REPO, "worktree", "add", "--quiet", "-b", task, str(root / path), "HEAD")
        register(ledger, repository=REPO, path=path, dispatch_id=dispatch["dispatch_id"],
                 purpose=task, artifact_ref=FILES[task], retention="temporary",
                 integration_ref="refs/heads/candidate", shared=False)
        assignments[task] = dispatch
    return assignments


def acknowledge(ledger, dispatch, now):
    member = dispatch["recipient"]
    message = dict(dispatch, kind="ack", sender=member, recipient=ledger.hub["member_id"],
                   sent_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"), message_id="ack-" + member,
                   reply_to=dispatch["message_id"], payload={})
    ledger.receive(message, source(ledger.project, member))


def handoff(ledger):
    members = ledger.project["members"]
    members.pop("h")
    members["next"] = _member("next", "hub", generation=2, assign="store", update="store")
    return Ledger(ledger.registry, source(ledger.project, "next"), clock=ledger.clock)
