"""Owner-selected evidence requirements. Unknown, self-reported and measured are distinct."""

from .validation import Hold, fields


def check(ok, reason="invalid_evidence"):
    if not ok:
        raise Hold(reason, "stage")


def validate_policy(policy):
    fields(policy, "stage.policy", "effort", "tools", "quarantine")
    check(policy["effort"] in ("requested", "observed"), "invalid_effort_policy")
    # Desktop cannot attest to removal of an agent's tools before dispatch.
    check(policy["tools"] == "unused", "tool_isolation_unverified")
    check(type(policy["quarantine"]) is bool)


def approval(plan, *, active):
    return dict(source="trusted_tp", owner_approval="recorded", normal_subscription_only=True,
                extra_cost_limit=0, fallback=False, retry=False, active=active,
                policy=plan["scope"]["evidence"], expires_at=plan["scope"]["expires_at"],
                destination=plan["destination"], max_per_role=1, max_per_check=1)


def assess(role, report, policy, *, hub=False):
    """Return allowlisted metadata only. Never fill an unobserved value from the plan."""
    names = ("model", "model_source", "requested_effort", "effort", "effort_source")
    if not hub:
        names += ("tools_available", "tool_uses", "tool_source")
    fields(report, "stage.evidence", *names)
    source = report["model_source"]
    check(source in ("agent_report", "owner_setting", "execution_record", "unavailable"))
    check(hub or source != "owner_setting")
    check(report["effort_source"] in ("execution_record", "unavailable"))
    model = report["model"]
    effort = report["effort"]
    requested = report["requested_effort"]
    check((model is None) == (source == "unavailable"))
    check((effort is None) == (report["effort_source"] == "unavailable"))
    check(all(v is None or type(v) is str for v in (model, requested, effort)))
    # A mismatched string can contain arbitrary data. Do not echo or persist it.
    reasons = []
    if model is None:
        reasons.append("model_unverified")
    elif model != role["model"]:
        reasons.append("model_mismatch")
    if requested is None:
        reasons.append("effort_request_unverified")
    elif requested != role["effort"]:
        reasons.append("effort_request_mismatch")
    if effort is not None and effort != role["effort"]:
        reasons.append("effort_mismatch")
    if effort is None and policy["effort"] == "observed":
        reasons.append("effort_unobserved")
    info = dict(model=model if model == role["model"] else None, model_source=source,
                requested_effort=requested if requested == role["effort"] else None,
                effort=effort if effort == role["effort"] else None, effort_source=report["effort_source"],
                source="hub_reported")
    if not hub:
        count, available, tool_source = (report[k] for k in ("tool_uses", "tools_available", "tool_source"))
        check(type(available) is bool or available is None)
        check(count is None or (type(count) is int and 0 <= count <= 1000000))
        check(tool_source in ("agent_report", "execution_record", "unavailable"))
        check((count is None) == (tool_source == "unavailable"))
        info.update(tool_uses=count, tools_available=available, tool_source=tool_source)
        if count is None:
            reasons.append("tool_usage_unknown")
        elif count:
            reasons.append("tool_used")
    return info, reasons


# New invitations describe both protocols so a v1 decision can never silently
# inherit the relaxed treatment of unknown effort.
GUIDE = """
## When stage status contains an approval object (protocol v2)
The TP has recorded the owner's scope and normal-subscription-only decision.
Do not ask for the same approval again. It is not proof of available quota:
block on limits, billing conflict, uncertainty or changes. App permissions apply.
Use the following instead of the v1 evidence formats above. Never fill gaps by guessing.
- begin {"evidence":{...}}. No additional normal_only confirmation.
- In submit and review replace model and effort fields by one evidence object.
  Keep all other fields. Record started with the original task id for each slot.
- Evidence keys for all roles: model (or null), model_source (agent_report,
  execution_record, owner_setting for Hub only, or unavailable), requested_effort
  (actually selected or passed to the agent, null if unknown), effort (measured
  value only, otherwise null), effort_source (execution_record or unavailable).
  An owner setting is a request, not a measurement. If effort is hidden use
  null and unavailable. Under policy requested, proceed if the request matches.
- For each non-Hub role include tools_available (boolean or null), tool_uses
  (integer or null), tool_source (agent_report, execution_record or unavailable).
  Ask each agent to report its model, actual tool use count and tool availability.
  Do not use work tools. Available but unused is acceptable. Unknown use is not.
- Submit returned files even when effort is unknown using the evidence above.
  Under observed policy missing measurements hold. If quarantine is approved,
  eligible replies can be kept as unverified text. Never execute them yourself.
- For a separate problem send block {"reason":"result_unknown","slot":"test",
  "phase":"submit"} with the actual affected role and phase. Reasons: billing,
  limit, intervention, result_unknown, model_unverified, effort_unobserved,
  tool_usage_unknown, tool_used, permission_denied, unknown. No raw messages.
  Once held, only use archive for already-started producers if status explicitly
  lists that slot under archive_allowed. Pass exactly the submit payload for it.
  Never relaunch, run checks or resume on hold. Report hold details to the TP.
"""
