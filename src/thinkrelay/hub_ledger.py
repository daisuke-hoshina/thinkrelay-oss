"""Bind one Hub workflow to the same dispatch and review protocol as local agents."""

from datetime import UTC, datetime

from .adapter import require
from .ledger import Ledger


WORKERS = ("implementation", "test")


def _member(role, key, product, **grants):
    return dict(role=role, product=product, session=key, generation=1, grants=grants)


def _selected(item):
    return {k: item[k] for k in ("vendor", "model", "effort")}


def connect(area, plan, *, create, target=None):
    project_id = plan["project_id"]
    root = area.parents[2]
    prefix = str(area.relative_to(root)) + "/"
    people = dict(tp=_member("thinking_partner", "tp", "local", request=prefix+"inbox", read_report=prefix+"inbox"),
                  hub=_member("hub", "hub", plan["profiles"]["hub"]["adapter"],
                              assign=prefix+"store", update=prefix+"store"))
    roles, tasks, caps = {}, {}, {}
    for key in (*WORKERS, "reviewer"):
        chosen = plan["profiles"][key]
        profile = _selected(chosen)
        rule = dict(requested=profile, alternatives=[], reason=chosen["selection"],
                    require_observation=True)
        if key == "reviewer":
            roles[key] = rule
            people[key] = _member("reviewer", key, chosen["adapter"], inspect=prefix+"work", review=prefix+"inbox")
        else:
            tasks[key] = rule
            people[key] = _member("spoke", key, chosen["adapter"], edit=prefix+"work/" + key, submit=prefix+"inbox")
        caps[key] = [dict(profile, selectable=True, observable=True, additional_cost=0)]
    # An unbuilt revision is never eligible for review. Bind the real commit before collection.
    project = dict(root=str(root), store=str(area / "store"), inbox=str(area / "inbox"),
                   members=people, startup=dict(complete=True, hooks=[]),
                   task=dict(owner=WORKERS[0], implementers=list(WORKERS), generation=1,
                             base_sha=plan["base"], target_sha=target or "0" * 40),
                   parallel=dict(owners={k: k for k in WORKERS}, capabilities=caps,
                                 policy=dict(roles=roles, tasks=tasks)))
    return Ledger(dict(schema_version=1, projects={project_id: project}),
                  source(project_id, "hub"), create=create)


def source(project_id, key):
    return dict(schema_version=1, project_id=project_id, member_id=key, session=key, generation=1)


def assign(ledger, plan):
    rid = plan["request_id"]
    pid = ledger.project_id
    deadline = datetime.fromtimestamp(plan["expires_at"], UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    common = dict(schema_version=1, project_id=pid, request_id=rid, sent_at=ledger._time())
    work = ledger.project["members"][WORKERS[0]]["grants"]["edit"].rsplit("/", 1)[0]
    refs = dict(spec_ref=plan["approval"], policy_ref=plan["config"], deadline=deadline)
    request = dict(common, kind="request", message_id="request", sender="tp", recipient="hub",
                   reply_to=None, payload=dict(refs, scope_ref=work, goal_ref=plan["goal_sha256"],
                   exclusions_ref="no-publication", criteria_ref="unittest", task_ids=list(WORKERS),
                   review_required=True))
    ledger.receive(request, source(pid, "tp"))
    for worker in WORKERS:
        message = dict(common, kind="dispatch", message_id="assign-" + worker, sender="hub",
                       recipient=worker, reply_to="request", dispatch_id="dispatch-" + worker,
                       task_id=worker, owner_generation=1, attempt=1,
                       payload=dict(refs, scope_ref=work + "/" + worker, depends_on=[]))
        ledger.receive(message, source(pid, "hub"))


def confirm(ledger, plan, snapshot, review_id):
    rid = plan["request_id"]
    for task in ledger.status(rid)["tasks"]:
        if task["state"] != "verified":
            ledger.verify(task["dispatch_id"], artifact_ref=task["artifact_ref"],
                          target_sha=snapshot["target_sha"], tests_ref=snapshot["evidence_ref"],
                          review_ref=review_id)
    check = ledger.check_integration(rid, source(ledger.project_id, "tp"), snapshot,
                                     review_id=review_id)
    require(check["matched"] and not check["merge_authorized"] and not check["push_authorized"]
            and ledger.status(rid)["complete"] and not ledger.pending(), "unverified_integration")
