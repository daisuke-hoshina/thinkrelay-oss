"""匿名化した一依頼の観測列から完了と未回収数を再計算し、参照値と比較する。"""

from .validation import Hold, version


_STATES = ("created", "assigned", "starting", "running", "unknown", "reported", "verified",
           "failed", "held", "cancelled")
_OBSERVATIONS = ("matched", "unknown", "unverified", "mismatch")
_REVIEWS = {"none": "review_missing", "pending": "review_pending", "pass": None,
            "reject": "review_reject", "invalidated": "review_invalidated"}


def _record(value, ref, names, flags=()):
    expected = names + flags
    if (type(value) is not dict or len(value) != len(expected)
            or any(type(k) is not str or k not in expected for k in value)
            or any(type(value[k]) is not bool for k in flags)):
        raise Hold("invalid_record", ref)


def _validate(trace, strict):
    if type(strict) is not bool:
        raise Hold("invalid_strict", "shadow.strict")
    _record(trace, "shadow", ("schema_version", "frames"))
    version(trace, "shadow")
    frames = trace["frames"]
    if type(frames) is not list or not 1 <= len(frames) <= 256:
        raise Hold("invalid_frames", "shadow.frames")
    count = None
    withdrawn = False
    for sequence, frame in enumerate(frames, 1):
        _record(frame, "frame", ("sequence", "tasks", "review", "reference"), ("withdrawn", "conflict"))
        if type(frame["sequence"]) is not int or frame["sequence"] != sequence:
            raise Hold("invalid_sequence", "frame.sequence")
        if withdrawn and not frame["withdrawn"]:
            raise Hold("withdrawal_reversed", "frame.withdrawn")
        withdrawn = frame["withdrawn"]
        if type(frame["review"]) is not str or frame["review"] not in _REVIEWS:
            raise Hold("invalid_review", "frame.review")
        tasks = frame["tasks"]
        if (type(tasks) is not list or not 1 <= len(tasks) <= 64
                or (count is not None and len(tasks) != count)):
            raise Hold("invalid_tasks", "frame.tasks")
        count = len(tasks)
        for task in tasks:
            _record(task, "task", ("state", "observation"), ("artifact", "evidence", "bound", "required"))
            if type(task["state"]) is not str or task["state"] not in _STATES:
                raise Hold("invalid_state", "task.state")
            if type(task["observation"]) is not str or task["observation"] not in _OBSERVATIONS:
                raise Hold("invalid_observation", "task.observation")
        reference = frame["reference"]
        _record(reference, "reference", ("uncollected",), ("complete",))
        missing = reference["uncollected"]
        if type(missing) is not int or not 0 <= missing <= count:
            raise Hold("invalid_uncollected", "reference.uncollected")
    return frames


def _predict(frame, strict):
    """判定には参照値を使わない。事実同士の矛盾は棄却せず、理由をすべて残す。"""
    tasks = frame["tasks"]
    missing = sum(not t["artifact"] for t in tasks)
    unobserved = sum(t["observation"] != "matched" for t in tasks)
    reasons = [key for key in ("withdrawn", "conflict") if frame[key]]
    if review := _REVIEWS[frame["review"]]:
        reasons.append(review)
    if any(t["state"] != "verified" for t in tasks):
        reasons.append("not_verified")
    if any(t["state"] == "unknown" for t in tasks):
        reasons.append("execution_unknown")
    if missing:
        reasons.append("missing_artifact")
    if any(not t["evidence"] for t in tasks):
        reasons.append("missing_evidence")
    if any(not t["bound"] for t in tasks):
        reasons.append("review_unbound")
    if any(t["observation"] == "mismatch" for t in tasks):
        reasons.append("observation_mismatch")
    if any(t["observation"] == "unverified" or
           (t["observation"] == "unknown" and (strict or t["required"])) for t in tasks):
        reasons.append("observation_unconfirmed")
    return dict(sequence=frame["sequence"], complete=not reasons, uncollected=missing,
                unobserved=unobserved, reasons=reasons)


def evaluate(trace, *, strict=False):
    """全件を検証してから比較する。strict は任意の未観測も完了を妨げる仮定。"""
    results = []
    for frame in _validate(trace, strict):
        result = _predict(frame, strict)
        reference = frame["reference"]
        result["differences"] = [k for k in ("complete", "uncollected") if result[k] != reference[k]]
        result["optimistic"] = result["complete"] and not reference["complete"]
        results.append(result)
    return dict(schema_version=1, strict=strict, compared=len(results),
                differences=sum(bool(r["differences"]) for r in results),
                optimistic=sum(r["optimistic"] for r in results), frames=results)
