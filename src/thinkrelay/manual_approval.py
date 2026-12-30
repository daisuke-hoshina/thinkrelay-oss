"""One owner decision, reported by a trusted local TP, for two text proposals.

Only the TP with the active registration can post this record. The authority
for the human decision is the TP, not an assertion in an incoming message.
Nothing here launches a model or changes a vendor's tool permissions.
"""

import time

from . import mailbox
from .adapter import digest, encode
from .validation import Hold, identifier


def _require(value, reason):
    if not value:
        raise Hold(reason, "manual_approval")


def _scope():
    # Closed profile. Extending to file access or running tests needs a new
    # policy and a new decision, even if the request id has not changed.
    return dict(hub=1, parallel_spokes=["python_proposal", "unittest_proposal"],
                calls_per_spoke=1, spoke_tools=False, output="text_only",
                service="claude_max_included_only", extra_cost_limit=0,
                retry=False, fallback=False)


def profile():
    return digest(encode(["manual-tp-approval-v1", _scope()]))


def join_with_tp_approval(root, hub):
    """Record the Hub's initial choice for this pair. This approves no job."""
    actor = mailbox._validate("join", hub)
    _require(actor["role"] == "hub", "wrong_role")

    def opt_in(events, event, result):
        event["tp_profile"] = profile()

    return mailbox._once(root, "join", hub, actor, before_append=opt_in)


def _require_opt_in(events, pair):
    _require(any(e["kind"] == "join" and e["sender"] == "hub" and e["pair"] == pair
                 and e.get("tp_profile") == profile() for e in events),
             "hub_tp_approval_not_enabled")


def proposal(partner, rid, text, *, expires_at):
    """Freeze the proposed input. This is not an approval."""
    _require(partner["role"] == "thinking_partner" and identifier(rid), "invalid_proposal")
    _require(type(expires_at) is int and type(text) is str, "invalid_proposal")
    return dict(version=1, project=partner["project_id"], pair=partner["pair_id"],
                request_id=rid, input_digest=digest(text.encode()), scope=_scope(),
                expires_at=expires_at)


def submit(root, partner, rid, text, *, approved, decision_id):
    """Trusted TP only. Pass the frozen, owner-approved proposal out of band.

    decision_id refers to the TP's original decision, not the task. Neither
    the identifier nor the input hash is included in a Hub acknowledgement.
    """
    _require(identifier(decision_id) and type(approved) is dict, "missing_decision")
    req = dict(partner, request_id=rid, text=text)
    actor = mailbox._validate("request", req)
    frozen = proposal(partner, rid, text, expires_at=approved.get("expires_at"))
    _require(encode(approved) == encode(frozen), "decision_mismatch")
    ref = digest(encode(["manual-v1", partner["project_id"], decision_id]))

    def record(events, event, result):
        _require_opt_in(events, event["pair"])
        _require(not any(e.get("decision_ref") == ref for e in events), "decision_used")
        _require(time.time() < frozen["expires_at"], "decision_expired")
        event.update(tp_decision=frozen, decision_ref=ref)

    def guard(data, sessions, joined, jobs):
        from .session_check import require_ready
        require_ready(data, sessions, joined, jobs, project=partner["project_id"])

    return mailbox._once(root, "request", req, actor, before_append=record, request_guard=guard)


def acknowledge(root, hub, rid, receipt):
    """Report consent only when committing the original request's first ack.

    The mailbox transaction has rechecked the pair, receipt, and state. A
    stop supersedes a claim. A stale grant never prevents a stop or a report.
    """
    req = dict(hub, request_id=rid, receipt=receipt)
    actor = mailbox._validate("ack", req)
    _require(actor["role"] == "hub", "wrong_role")

    def confirm(events, event, result):
        _require(result["status"] == "received", "wrong_delivery")
        source = next(e for e in events if e["kind"] == "request"
                      and e["pair"] == event["pair"] and e["request_id"] == rid)
        plan = source.get("tp_decision")
        if plan is None:
            return
        _require_opt_in(events, event["pair"])
        _require(source["sender"] == "thinking_partner" and source.get("decision_ref")
                 and type(plan) is dict, "invalid_decision")
        expected = proposal(dict(hub, role=source["sender"]), rid, source["text"],
                            expires_at=plan.get("expires_at"))
        _require(encode(expected) == encode(plan), "decision_mismatch")
        if time.time() >= expected["expires_at"]:
            result["owner_approval"] = dict(status="expired", delegate_once=False)
            return
        result["owner_approval"] = dict(status="verified_by_tp", delegate_once=True,
                                        scope=expected["scope"], expires_at=expected["expires_at"])

    return mailbox._once(root, "ack", req, actor, before_append=confirm)
