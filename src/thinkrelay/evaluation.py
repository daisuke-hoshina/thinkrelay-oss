"""Project a trusted local progress snapshot to an anonymous shadow frame."""

from .profiles import observe_profile
from .shadow import evaluate
from .validation import Hold, identifier, revision_pair


def _require(condition):
    if not condition:
        raise Hold("invalid_snapshot", "progress")


def _reference(value):
    if value is None:
        return False
    _require(identifier(value))
    return True


def _project_task(task, review):
    _require(isinstance(task, dict))
    profile = task["profile"]
    if profile is None:
        observation, required = "unknown", False
        # The standard profiled workflow cannot verify without the record.
        _require(task["state"] != "verified")
    else:
        _require(isinstance(profile, dict))
        observation = profile.get("observation_status", "unknown")
        required = profile.get("require_observation", False)
        if observation == "matched":
            _require(isinstance(profile.get("selected"), dict))
            _require(observe_profile(profile, profile.get("observed"))["observation_status"] == "matched")
        if task["state"] == "verified":
            _require("observation_status" in profile and "require_observation" in profile)

    tested = _reference(task["tests_ref"])
    received = _reference(task["result_id"])
    evidence = _reference(task["evidence_ref"])
    bound = _reference(task["review_ref"])
    if review is None:
        bound = False
    else:
        # A re-review pins the integrated fix. The task retains its first
        # submission SHA, so follow the verification's review and test refs.
        bound = (bound and tested and task["review_ref"] == review["review_id"]
                 and task["tests_ref"] == review["snapshot"]["evidence_ref"])
    return dict(state=task["state"], artifact=_reference(task["artifact_ref"]),
                evidence=received and evidence and tested, bound=bound,
                observation=observation, required=required)


def project(progress, *, sequence, review=None):
    """Use one v0.4 progress result and its current pinned review, never a DB handle.

    Run this at the trusted sender. Keep the original in the source project.
    Inputs must describe a single, stable checkpoint of a profiled request.
    """
    try:
        _require(isinstance(progress, dict) and identifier(progress["request_id"]))
        tasks = progress["tasks"]
        _require(isinstance(tasks, list) and 1 <= len(tasks) <= 64)
        names = [t["task_id"] for t in tasks]
        _require(all(map(identifier, names)) and len(set(names)) == len(names))
        _require(all(t["request_id"] == progress["request_id"] for t in tasks))
        outstanding = progress["uncollected"]
        _require(isinstance(outstanding, list) and all(map(identifier, outstanding)))
        _require(len(set(outstanding)) == len(outstanding) and set(outstanding) <= set(names))
        if review is None:
            _require("review_id" not in progress and "review_state" not in progress)
        else:
            _require(isinstance(review, dict) and review["request_id"] == progress["request_id"])
            _require(identifier(review["review_id"]) and review["review_id"] == progress["review_id"])
            _require(progress["review_state"] == review["state"] and review["state"] != "none")
            _require(identifier(review["snapshot"]["evidence_ref"]))
            revision_pair(review["snapshot"], "snapshot")
        _require(type(sequence) is int and 1 <= sequence <= 256)
        frame = dict(sequence=sequence, withdrawn=progress["withdrawn"],
                     conflict=_reference(progress["hold_reason"]), review=progress.get("review_state", "none"),
                     tasks=[_project_task(task, review) for task in tasks],
                     reference=dict(complete=progress["complete"], uncollected=len(outstanding)))
    except (KeyError, TypeError, IndexError):
        raise Hold("invalid_snapshot", "progress") from None
    # Reuse the exact outbound vocabulary, even when processing an isolated frame.
    evaluate(dict(schema_version=1, frames=[dict(frame, sequence=1)]))
    return frame
