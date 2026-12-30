"""Hub-led development delegation for the Thinking Partner (Desktop stage v2).

The owner and TP fix purpose, acceptance and limits once. The Hub plans, delegates,
integrates and reports. This module only builds, issues and assesses such a stage.

    from thinkrelay import delegation, stage

    spec = dict(base=sha, purpose="...", acceptance="...", expires_at=deadline,
                model="claude-opus-5-6", effort="high", read=[], local=[],
                write=dict(implementation=["src/x.py"], test=["tests/test_x.py"],
                           evaluation=["examples/eval_x.py"]),
                checks=[dict(id=slot, resource="cpu", seconds=30,
                             files=["src/x.py", "tests/test_x.py", "examples/eval_x.py"],
                             argv=["/usr/bin/python3", "-IBS", script])
                        for slot, script in (("test", "tests/test_x.py"),
                                             ("evaluation", "examples/eval_x.py"))])
    proposal = delegation.preview(root, partner, rid, spec)   # show it to the owner
    delegation.issue(root, partner, rid, spec, approved=approved,
                     decision_id=decision_id, normal_only=True)   # one attempt
    stage.partner_command(root, partner, "stage-collect", rid)
    delegation.assess(stage.status(root, partner, rid), candidate_sha)

`approved` and `decision_id` are passed unchanged to the existing stage.issue.
assess returns "accept", "reject" or "hold"; it never grants or runs anything.
"""

import re

from . import stage, stage_policy

PRODUCERS = ("implementation", "test", "evaluation")
ROLES = ("hub", *PRODUCERS, "reviewer")
CHECKS = ("test", "evaluation")
_SPEC = {"base", "purpose", "acceptance", "expires_at", "model", "effort",
         "read", "local", "write", "checks"}
_CHECK = {"id", "resource", "files", "argv", "seconds"}
_PYTHON = ["/usr/bin/python3", "-IBS"]
_INSTRUCTIONS = """[Hub主導の開発委任: 固定指示]
1. 本人とThinking Partnerは目的・受入条件・権限の設定と成果評価を担う。Hubは実施計画、詳細分担と順序、委任、回収、統合、差戻し管理、報告を担う。
2. Hubはimplementation、test、evaluationを別々の担当へ各1回だけ委任する。testとevaluationは実装を見ず、目的と受入条件から独立に作る。
3. 全提出物を1つの候補に固定し、同一候補をtest、evaluationの順に検査する。
4. 両方の合格後だけ、作成に関与していないreviewerが同一候補の統合差分全体を1回だけ審査する。
5. 差戻しは自動で修正・承認・再送しない。Hubが修正の必要と根拠を報告する。修正には新しい許可、別候補、全検査と再審査が必要。
6. 不明、上限、追加請求、失敗があれば保留して報告する。代替、権限の拡大、pushは行わない。"""


def _need(ok, message):
    if not ok:
        raise ValueError(message)


def _is_sha(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{40}", value) is not None


def _paths(value):
    """Return a copy of a list of unique, plain relative paths."""
    _need(type(value) is list and all(type(name) is str for name in value),
          "paths must be a list of strings")
    _need(len(set(value)) == len(value), "duplicate path")
    for name in value:
        parts = name.lower().split("/")
        _need(name.isprintable() and "\\" not in name and
              not {"", ".", "..", ".git"} & set(parts), "unsafe path")
    return list(value)


def _check(task, slot, scripts, outputs):
    _need(type(task) is dict and set(task) == _CHECK, "check needs exactly the documented keys")
    _need(task["id"] == slot and task["resource"] == "cpu",
          "checks must be test then evaluation, on cpu")
    files, argv, seconds = _paths(task["files"]), task["argv"], task["seconds"]
    _need(set(outputs) <= set(files), "each check must cover every submitted file")
    _need(type(argv) is list and len(argv) == 3 and argv[:2] == _PYTHON and argv[2] in scripts,
          "check must run one script submitted by its own role")
    _need(type(seconds) is int and 1 <= seconds <= 60, "seconds must be 1..60")
    return dict(id=slot, resource="cpu", files=files, argv=list(argv), seconds=seconds)


def scope(spec):
    """Build a complete v2 stage scope from one owner-approved spec. Pure."""
    _need(type(spec) is dict and set(spec) == _SPEC, "spec needs exactly the documented keys")
    _need(_is_sha(spec["base"]), "base must be a 40-digit lowercase hex id")
    _need(type(spec["expires_at"]) is int and spec["expires_at"] > 0,
          "expires_at must be a positive integer")
    for name in ("purpose", "acceptance", "model", "effort"):
        _need(type(spec[name]) is str and spec[name].strip(), name + " must be non-empty text")

    read, local, write = _paths(spec["read"]), _paths(spec["local"]), spec["write"]
    _need(type(write) is dict and set(write) == set(PRODUCERS),
          "write needs implementation, test and evaluation")
    write = {slot: _paths(write[slot]) for slot in PRODUCERS}
    outputs = [name for names in write.values() for name in names]
    _need(all(write.values()) and len(set(outputs)) == len(outputs),
          "write lists must be non-empty and disjoint")
    _need(not set(local) & set(read + outputs), "local paths must stay local")

    tasks = spec["checks"]
    _need(type(tasks) is list and len(tasks) == len(CHECKS),
          "exactly the test and evaluation checks are required")
    result = dict(
        base=spec["base"],
        purpose=spec["purpose"] + "\n\n" + _INSTRUCTIONS,
        acceptance=spec["acceptance"],
        expires_at=spec["expires_at"],
        roles={slot: dict(model=spec["model"], effort=spec["effort"], read=list(read),
                          write=write.get(slot, [])) for slot in ROLES},
        local=local,
        checks=[_check(task, slot, write[slot], outputs) for task, slot in zip(tasks, CHECKS)],
        evidence=dict(effort="requested", tools="unused", quarantine=True),
    )
    # The existing policy stays authoritative for text, paths, models and limits.
    stage_policy._validate(result)
    return result


def preview(root, partner, rid, spec):
    """Return the existing stage proposal. Issues and authorizes nothing."""
    return stage.propose(root, partner, rid, scope(spec))


def issue(root, partner, rid, spec, *, approved, decision_id, normal_only):
    """Issue once through stage.issue, which checks the approval and fixed proposal."""
    _need(normal_only is True, "only the normal subscription is allowed")
    return stage.issue(root, partner, rid, scope(spec), approved=approved,
                       decision_id=decision_id, normal_only=normal_only)


def _checked(item, slot):
    return (type(item) is dict and item.get("slot") == slot and item.get("passed") is True and
            type(item.get("milliseconds")) is int and item["milliseconds"] >= 0)


def assess(report, target):
    """Judge a trusted stage.status report for one candidate. Pure.

    Anything missing, unfinished or inconsistent is "hold". "reject" only reports the
    review result; a fix needs new permission, a new candidate, all checks and a review.
    """
    if type(report) is not dict or not _is_sha(target):
        return "hold"
    roles, checks = report.get("roles"), report.get("checks")
    complete = (
        report.get("status") == "collected" and report.get("target") == target and
        # A missing key is missing evidence, not "no hold".
        all(name in report and report[name] is None for name in ("hold", "pending_operation")) and
        type(roles) is dict and set(roles) == set(ROLES) and
        all(type(role) is dict and role.get("state") == "reported" for role in roles.values()) and
        type(checks) is list and len(checks) == len(CHECKS) and
        all(_checked(item, slot) for item, slot in zip(checks, CHECKS)) and
        type(report.get("reviews")) is int and report["reviews"] == 1
    )
    verdict = report.get("verdict")
    return verdict if complete and verdict in ("accept", "reject") else "hold"
