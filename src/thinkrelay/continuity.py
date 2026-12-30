"""Compact の境界を照合する。保存や通知には承認・予約・起動の効力はない。"""

from datetime import UTC, datetime, timedelta
import json
import time

from .continuity_schema import MAX_INTEGER, validate_binding, validate_current
from .continuity_store import digest, journal
from .validation import Hold, Refusal


_STAGES = ("pre", "post", "resume", "unattended")
_SOURCE_ERRORS = ("invalid_current", "inconsistent_usage", "tracked_private", "nested_project",
                  "binding_changed")
_GROUPS = {
    "decision_updated": ("decision_ref", "task_ref", "decision_version", "allowed", "revoked"),
    "run_updated": ("run_version", "used", "completion_ref"),
    "head_changed": ("head",),
    "dirty_changed": ("dirty",),
    "messages_updated": ("pending",),
    "context_updated": ("context_refs",),
}


def _utcnow():
    return datetime.now(UTC)


def _stamp(clock):
    try:
        now = clock()
        if isinstance(now, datetime) and now.utcoffset() == timedelta(0):
            return now.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except Exception:
        pass
    raise Hold("invalid_clock", "continuity.clock")


def _key(binding, boundary_id, sequence):
    validate_binding(binding, boundary_id)
    if type(sequence) is not int or not 1 <= sequence <= MAX_INTEGER:
        raise Hold("invalid_sequence", "continuity.sequence")
    return dict(binding={key: digest(value) for key, value in binding.items()},
                boundary=digest(boundary_id), sequence=sequence)


def _read_once(read):
    data = read()
    validate_current(data)
    # 同じ辞書やリストを再利用する読み取り元でも、先の観測を変更させない。
    return json.loads(json.dumps(data))


def _stable(read):
    # 同期の原本アダプター自身にも、個々の I/O の時間制限が必要。
    until = time.monotonic() + 5
    for _ in range(3):
        if time.monotonic() >= until:
            break
        try:
            first = _read_once(read)
            if time.monotonic() >= until:
                break
            second = _read_once(read)
            if time.monotonic() < until and first == second:
                return second
        except Refusal as error:
            reason = error.args[0] if error.args and type(error.args[0]) is str else None
            if reason == "source_changed":
                continue
            if reason in _SOURCE_ERRORS:
                raise Hold(reason, "continuity.current") from None
            raise Hold("source_unavailable", "continuity.current") from None
        except Exception:
            raise Hold("source_unavailable", "continuity.current") from None
    raise Hold("source_changed", "continuity.current")


def _fingerprint(current):
    return {change: digest([current[k] for k in fields]) for change, fields in _GROUPS.items()}


def _result(status, reason):
    return dict(status=status, reason=reason, notify=False, execution_candidates=[])


def _remaining(current):
    return 0 if current["revoked"] else current["allowed"] - current["used"]


def _regression(previous, observation):
    # 判断と実行の版は独立している。片方が進んでも、もう片方の同版の矛盾は残る。
    reversed_version = False
    for event in previous:
        if event.get("subject") != observation["subject"]:
            continue
        for side in ("decision", "run"):
            version, fingerprint = side + "_version", side + "_digest"
            if observation[version] < event[version]:
                reversed_version = True
            elif observation[version] == event[version] and observation[fingerprint] != event[fingerprint]:
                return "version_conflict"
    return "version_reversed" if reversed_version else None


def _event(key, stage, at, status, reason, *, generated=False, **metadata):
    return dict(key=key, stage=stage, at=at, status=status, reason=reason, generated=generated,
                output="emitted" if stage == "output" else "unknown", **metadata)


def _mismatch(events, key, stage):
    """セッションごとの連番を確認。誤配送は別の正当な保存を妨げない。"""
    scope = key["binding"]
    keys = [e["key"] for e in events if e["key"]["binding"] == scope]
    # 遅れて届いた出力記録は最新の境界を指すとは限らない。
    if max((k["sequence"] for k in keys), default=0) > key["sequence"]:
        return "stale_boundary"
    for other in keys:
        if other["sequence"] == key["sequence"] and other["boundary"] != key["boundary"]:
            return "boundary_mismatch"
        if other["boundary"] == key["boundary"]:
            return None if other == key else "sequence_mismatch"
    if stage != "pre":
        candidates = [e["key"]["binding"] for e in events if e["key"]["boundary"] == key["boundary"]]
        if candidates:
            for field in ("project_id", "repo_id", "worktree_id", "product", "session_id"):
                candidates = [c for c in candidates if c[field] == scope[field]]
                if not candidates:
                    return field.removesuffix("_id") + "_mismatch"
    return None


def _compare(saved, fingerprint, now, ttl, expired):
    elapsed = datetime.fromisoformat(now) - datetime.fromisoformat(saved["at"])
    if expired or elapsed // timedelta(seconds=1) >= min(saved["ttl"], ttl):
        return "fresh_only", "expired"
    for reason in _GROUPS:
        if fingerprint[reason] != saved["snapshot"][reason]:
            return "refreshed", reason
    return "verified", "unchanged"


def _process(log, key, stage, read, ttl, clock, registration, resume_source):
    now = _stamp(clock)
    accepted = [e for e in log.events if not e.get("rejected")]
    session = [e for e in accepted if e["key"]["binding"] == key["binding"]]
    previous = [e for e in session if e["key"] == key]
    saved = next((e for e in previous if "snapshot" in e), None)
    last = max((e["at"] for e in session), default=now)

    def finish(status, reason, current=None, **metadata):
        result = _result(status, reason)
        if (current is not None and stage in ("resume", "unattended")
                and not any(e["generated"] for e in previous)):
            result.update(notify=True, current=dict(current, remaining=_remaining(current)))
        if resume_source is not None:
            metadata["source"] = resume_source
        log.append(_event(key, stage, now, status, reason, generated=result["notify"], **metadata))
        return result

    if reason := _mismatch(accepted, key, stage):
        return finish("skipped", reason, rejected=True)
    # A normal application restart can precede the first compression. Do not
    # consume a sequence or authorize a notice until a matching post was verified.
    if saved and saved.get("registration") != registration:
        return _result("skipped", "registration_mismatch")
    if registration is not None and stage == "resume":
        posts = [e for e in previous if e["stage"] == "post"]
        if not posts or posts[-1]["status"] not in ("verified", "refreshed", "fresh_only"):
            return _result("skipped", "post_unconfirmed")
    if now < last:
        return finish("skipped", "clock_reversed", rejected=True)
    if stage == "pre":
        if any(e["stage"] != "pre" for e in previous):
            return finish("skipped", "late_pre")
        if saved:
            return finish("saved", "duplicate_pre")
        log.begin_save(_event(key, stage, now, "saving", "incomplete_snapshot"))
    elif not saved:
        reason = "incomplete_snapshot" if any(e["stage"] == "pre" for e in previous) else "missing_snapshot"
        return finish("skipped", reason)

    try:
        current = _stable(read)
    except Hold as error:
        reason = error.args[0]
        return finish("retry" if reason == "source_changed" else "skipped", reason)
    after = _stamp(clock)
    if after < now:
        return finish("skipped", "clock_reversed")
    now = after
    fingerprint = _fingerprint(current)
    observation = dict(subject=digest([current["task_ref"], current["decision_ref"]]),
                       decision_version=current["decision_version"], run_version=current["run_version"],
                       decision_digest=fingerprint["decision_updated"], run_digest=fingerprint["run_updated"])
    # 通知は境界ごとだが、同一セッション・同一対象の判断版や実行版は境界を越えて続く。
    if reason := _regression(session, observation):
        # 両方の観測を残す。旧値への差し戻しも、矛盾した版を再利用できない。
        return finish("skipped", reason, **observation)
    if stage == "pre":
        if registration is not None:
            observation["registration"] = registration
        return finish("saved", "saved", ttl=ttl, snapshot=fingerprint, **observation)
    expired = any(e["status"] == "fresh_only" for e in previous)
    status, reason = _compare(saved, fingerprint, now, ttl, expired)
    return finish(status, reason, current, **observation)


def process(*, store, binding, boundary_id, sequence, stage, read, ttl_seconds, clock=_utcnow,
            registration=None, resume_source=None):
    """照合ごとに正本を読み、通知を生成する場合だけ現行の内容を返す。"""
    key = _key(binding, boundary_id, sequence)
    if (type(stage) is not str or stage not in _STAGES or not callable(read) or type(ttl_seconds) is not int
            or not 1 <= ttl_seconds <= MAX_INTEGER):
        raise Hold("invalid_input", "continuity")

    if registration is not None and (not isinstance(registration, str) or len(registration) != 64
                                     or any(c not in "0123456789abcdef" for c in registration)):
        raise Hold("invalid_registration", "continuity")
    if resume_source is not None and (registration is None or stage != "resume"
                                      or resume_source not in ("compact", "resume")):
        raise Hold("invalid_resume_source", "continuity")

    def bound_read():
        if _key(binding, boundary_id, sequence) != key:
            raise Hold("binding_changed", "continuity.binding")
        current = read()
        if _key(binding, boundary_id, sequence) != key:
            raise Hold("binding_changed", "continuity.binding")
        return current

    try:
        with journal(store, create=registration is None or stage == "pre") as log:
            return _process(log, key, stage, bound_read, ttl_seconds, clock, registration, resume_source)
    except Hold as error:
        return _result("retry" if error.args[0] == "store_busy" else "skipped", error.args[0])


def record_output(*, store, binding, boundary_id, sequence, clock=_utcnow):
    """生成済み通知の出力を追記する。出力元の flush 成功後に限って呼ぶ。"""
    key = _key(binding, boundary_id, sequence)
    with journal(store) as log:
        previous = [e for e in log.events if e["key"] == key]
        if not any(e["generated"] for e in previous):
            raise Hold("not_generated", "continuity.output")
        if any(e["stage"] == "output" for e in previous):
            return
        now = _stamp(clock)
        if now < max(e["at"] for e in previous if not e.get("rejected")):
            raise Hold("clock_reversed", "continuity.clock")
        log.append(_event(key, "output", now, "emitted", "output_recorded"))


def audit(*, store, binding, boundary_id, sequence):
    """指定境界だけの段階と理由を返す。会話への配信と実際の判断は観測できない。"""
    key = _key(binding, boundary_id, sequence)
    fields = ("at", "stage", "status", "reason", "generated", "output", "source")
    with journal(store) as log:
        return [dict({field: e[field] for field in fields if field in e}, delivery="unknown", decision="unknown")
                for e in log.events if e["key"] == key]
