"""Build the exact, size-limited payload sent to an independent reviewer.

This module is pure: it performs no I/O and never modifies its arguments.
Whether the listed paths are safe or permitted to be sent must be checked
separately by the caller.
"""

import json
import re

__all__ = ["make_payload"]

_MAX_PAYLOAD_BYTES = 61440
_MAX_PATHS = 64
_MAX_PATH_CHARS = 1024
_MAX_PATH_SEGMENTS = 32

_SPEC_KEYS = frozenset(
    ("request_id", "base", "target", "criteria", "paths", "checks_passed")
)

_ID_RE = re.compile(r"[a-z][a-z0-9_-]{0,47}")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_SEGMENT_RE = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,126}")


def _has_str_keys(value):
    """Return True for a plain dict whose keys are all plain str."""
    return type(value) is dict and all(type(key) is str for key in value)


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _is_text(value):
    """Return True for a plain str without NUL that is encodable as UTF-8."""
    if type(value) is not str:
        return False
    # Every character needs at least one byte in the final payload.
    if len(value) > _MAX_PAYLOAD_BYTES or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_path(value):
    if type(value) is not str or not 1 <= len(value) <= _MAX_PATH_CHARS:
        return False
    segments = value.split("/")
    if len(segments) > _MAX_PATH_SEGMENTS:
        return False
    return all(_SEGMENT_RE.fullmatch(segment) for segment in segments)


def make_payload(spec, files) -> bytes | None:
    """Return the canonical UTF-8 JSON payload, or None if anything is invalid."""
    if not _has_str_keys(spec) or set(spec) != _SPEC_KEYS:
        return None

    request_id = spec["request_id"]
    base = spec["base"]
    target = spec["target"]
    criteria = spec["criteria"]
    paths = spec["paths"]

    if spec["checks_passed"] is not True:
        return None
    if not _matches(_ID_RE, request_id):
        return None
    if not _matches(_COMMIT_RE, base) or not _matches(_COMMIT_RE, target):
        return None
    if base == target:
        return None
    if not _is_text(criteria) or not criteria.strip():
        return None

    if type(paths) is not list or not 1 <= len(paths) <= _MAX_PATHS:
        return None
    if not all(_is_path(path) for path in paths):
        return None
    allowed = set(paths)
    if len(allowed) != len(paths):
        return None

    if type(files) is not dict or len(files) != len(paths):
        return None
    if not _has_str_keys(files) or set(files) != allowed:
        return None
    if not all(_is_text(text) for text in files.values()):
        return None

    payload = json.dumps(
        {
            "request_id": request_id,
            "base": base,
            "target": target,
            "criteria": criteria,
            "checks_passed": True,
            "files": files,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    if len(payload) > _MAX_PAYLOAD_BYTES:
        return None
    return payload
