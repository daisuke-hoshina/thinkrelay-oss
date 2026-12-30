"""承認済み CPU 実験の実行直前に使う条件照合。

このモジュールは仕様の検査、正規化、照合だけを行う。承認そのものの管理、
プログラムの実行、ファイルや通信の操作は扱わない。例外の文言は固定で、
渡された値を含めない。
"""

import json
import re

__all__ = ["freeze_job", "match_job"]

_JOB_ID = re.compile(r"[a-z][a-z0-9_-]{0,47}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ARGUMENT = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}")

_DIGEST_KEYS = ("runtime_sha256", "program_sha256", "input_sha256")
_INTEGER_RANGES = {
    "input_size": (0, 2**40),
    "wall_seconds": (1, 60),
    "memory_mib": (16, 512),
    "output_bytes": (1, 1048576),
}
_MAX_ARGUMENTS = 8
_METRICS = frozenset({"count", "progress", "passed"})
_KEYS = frozenset({"job_id", "argv", "metrics", *_DIGEST_KEYS, *_INTEGER_RANGES})


def _check_text(value, pattern, message):
    # 派生型は比較や変換を上書きできるため、組込み型そのものだけを許す。
    if type(value) is not str or pattern.fullmatch(value) is None:
        raise ValueError(message)
    return value


def _check_integer(value, low, high, message):
    # type() の一致で bool と float を除外する。
    if type(value) is not int or not low <= value <= high:
        raise ValueError(message)
    return value


def _check_argv(value):
    if type(value) is not list:
        raise ValueError("invalid argv")
    items = list(value)
    if len(items) > _MAX_ARGUMENTS:
        raise ValueError("invalid argv")
    for item in items:
        _check_text(item, _ARGUMENT, "invalid argv")
    return items


def _check_metrics(value):
    if type(value) is not list:
        raise ValueError("invalid metrics")
    items = list(value)
    if len(items) > len(_METRICS):
        raise ValueError("invalid metrics")
    for item in items:
        if type(item) is not str or item not in _METRICS:
            raise ValueError("invalid metrics")
    if len(set(items)) != len(items):
        raise ValueError("invalid metrics")
    return items


def _validated_copy(spec, *, max_wall_seconds=60):
    """仕様を検査し、入力と独立した新しい dict を返す。"""
    if type(spec) is not dict:
        raise ValueError("invalid job specification")
    source = dict(spec)
    if len(source) != len(_KEYS):
        raise ValueError("invalid job specification keys")
    for key in source:
        if type(key) is not str or key not in _KEYS:
            raise ValueError("invalid job specification keys")

    result = {"job_id": _check_text(source["job_id"], _JOB_ID, "invalid job_id")}
    for key in _DIGEST_KEYS:
        result[key] = _check_text(source[key], _SHA256, "invalid digest")
    for key, (low, high) in _INTEGER_RANGES.items():
        if key == "wall_seconds":
            high = max_wall_seconds
        result[key] = _check_integer(source[key], low, high, "invalid integer field")
    result["argv"] = _check_argv(source["argv"])
    result["metrics"] = _check_metrics(source["metrics"])
    return result


def _canonical_bytes(job):
    text = json.dumps(
        job, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return text.encode("utf-8")


def freeze_job(spec):
    """仕様を検査し、正規 JSON の UTF-8 bytes を返す。不正なら ValueError。"""
    return _canonical_bytes(_validated_copy(spec))


def match_job(approved, actual, job_id):
    """要求 ID と正規 bytes がともに完全一致した場合だけ True を返す。

    approved は freeze_job が返した信頼済みの bytes であること。
    承認の有無や有効性は呼出側が管理する。不正な形式は False になる。
    """
    if type(approved) is not bytes or type(job_id) is not str:
        return False
    try:
        job = _validated_copy(actual)
    except ValueError:
        return False
    return job["job_id"] == job_id and _canonical_bytes(job) == approved
