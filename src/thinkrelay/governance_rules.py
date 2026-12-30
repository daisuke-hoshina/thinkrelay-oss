"""実行判断・個別の実行条件・観測証拠の検査。金額は共通の整数単位。"""

from .messages import encode, timestamp
from .validation import Deny, Hold, fields, identifier, identifiers


_SCOPE = ("project_id", "request_id", "task_id", "target", "operation", "data_ref", "input_ref")
_DECISION = (*_SCOPE, "decision_id", "source_ref", "kind", "actor", "stop_rule")
_RECEIPT_IDS = ("run_id", "external_id", "evidence_ref", "artifact_ref")
_RECEIPT_COUNTS = ("cost", "expected_count", "actual_count")
_RECEIPT = {*_RECEIPT_IDS, *_RECEIPT_COUNTS, "exit_code", "checked"}


def _count(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def decision(value):
    fields(value, "decision", *_DECISION, "cases", "limit", "budget", "max_cost", "expires_at")
    identifiers(value, "decision", *_DECISION)
    if value["kind"] != "approved" or value["stop_rule"] != "finish_inflight":
        raise Deny("not_approved", "decision")
    cases = value["cases"]
    if (type(cases) is not list or not cases or not all(map(identifier, cases))
            or len(cases) != len(set(cases))):
        raise Hold("invalid_cases", "decision.cases")
    if not all(_count(value[k]) for k in ("limit", "budget", "max_cost")) or not value["limit"]:
        raise Hold("invalid_limit", "decision")
    timestamp(value["expires_at"])
    return dict(value, cases=list(cases))


def conditions(approval, job):
    fields(job, "job", *_SCOPE, "case", "attempt", "cost")
    identifiers(job, "job", *_SCOPE, "case")
    if any(job[k] != approval[k] for k in _SCOPE) or job["case"] not in approval["cases"]:
        raise Deny("outside_decision", "job")
    if type(job["attempt"]) is not int or job["attempt"] != 1:
        raise Deny("invalid_attempt", "job.attempt")
    if not _count(job["cost"]) or job["cost"] > approval["max_cost"]:
        raise Hold("cost_unverified", "job.cost")
    # 依頼・判断・経路・費用を取り替えても同じ実行には一つの枠しか取れない。
    return encode([job[k] for k in (*_SCOPE, "case", "attempt") if k != "request_id"])


def late_cost_conflict(run_id, limit, known, receipt):
    """完了後の費用だけを先に照合し、部分応答や他の不一致でも超過を見落とさない。"""
    if type(receipt) is not dict or receipt.get("run_id") not in (None, run_id) or "cost" not in receipt:
        return None
    cost = receipt["cost"]
    if type(cost) is int and cost == known["cost"]:
        return None
    observation = {k: receipt[k] for k in _RECEIPT_IDS if identifier(receipt.get(k))}
    if type(cost) is not int or cost < 0:
        return "cost_unverified", observation
    # 整数変換の桁数制限に達するような異常値でも、保留自体を取り消さない。
    observation["cost"] = cost if cost.bit_length() <= 4096 else "out_of_range"
    return ("cost_exceeded" if cost > limit else "cost_conflict"), observation


def observe(run_id, limit, known, receipt):
    """同じ実行の既知の項目を固定し、不明な観測に限り後の証拠で補う。"""
    if type(receipt) is not dict:
        return known, "unknown", "missing_receipt"
    if receipt.get("run_id") is not None and receipt["run_id"] != run_id:
        return known, "unknown", "wrong_run"
    values = {k: receipt[k] for k in _RECEIPT_IDS if identifier(receipt.get(k))}
    values.update({k: receipt[k] for k in _RECEIPT_COUNTS if _count(receipt.get(k))})
    if type(receipt.get("exit_code")) is int and -(2**63) <= receipt["exit_code"] < 2**63:
        values["exit_code"] = receipt["exit_code"]
    if type(receipt.get("checked")) is bool:
        values["checked"] = receipt["checked"]
    if any(values[k] != known[k] for k in values.keys() & known.keys()):
        return known, "unknown", "receipt_conflict"
    observed = dict(known, **values)
    if type(receipt.get("cost")) is int and receipt["cost"] > limit:
        return observed, "unknown", "cost_exceeded"
    if receipt.keys() != _RECEIPT or values.keys() != _RECEIPT or values["expected_count"] == 0:
        return observed, "unknown", "incomplete_receipt"
    if values["exit_code"] != 0:
        return observed, "failed", "execution_failed"
    if not values["checked"] or values["expected_count"] != values["actual_count"]:
        return observed, "failed", "verification_failed"
    return observed, "verified", None
