"""Bounded input copy and result filtering for approved short CPU experiments.

This module never opens, closes, locates or publishes files. The caller owns
the handles, discards the temporary destination on failure and decides whether
a copy may be used. Error messages are fixed text and carry no input data.
"""

import hashlib
import re

__all__ = ["copy_checked", "summary"]

_CHUNK_BYTES = 65536
_MAX_INPUT_BYTES = 2**40
_SHA256 = re.compile(r"[0-9a-f]{64}")
_INT_LIMITS = {"count": 1_000_000, "progress": 100}
_METRICS = frozenset({"count", "progress", "passed"})


def _is_int_between(value, low, high):
    # An exact type check also rejects bool, which is a subclass of int.
    return type(value) is int and low <= value <= high


# The I/O helpers raise outside their except blocks so that the original
# exception, which may contain input data, is not attached as context.


def _read_some(src, limit):
    try:
        chunk = src.read(limit)
    except Exception:
        chunk = None
    if type(chunk) is not bytes or len(chunk) > limit:
        raise ValueError("input read failed")
    return chunk


def _write_all(dst, chunk):
    try:
        written = dst.write(chunk)
    except Exception:
        written = None
    if type(written) is not int or written != len(chunk):
        raise ValueError("output write failed")


def _flush(dst):
    # A buffered destination can report a write failure only when flushed.
    try:
        flush = getattr(dst, "flush", None)
        if flush is not None:
            flush()
        flushed = True
    except Exception:
        flushed = False
    if not flushed:
        raise ValueError("output write failed")


def copy_checked(src, dst, *, size, sha256):
    """Copy exactly ``size`` bytes from src to dst and verify their SHA-256.

    Return None only when the source ended at ``size`` bytes, every write was
    complete and the digest matched. Otherwise raise ValueError; dst may then
    hold partial data that the caller must discard. Handles are left open.
    """
    if not _is_int_between(size, 0, _MAX_INPUT_BYTES):
        raise ValueError("invalid size")
    if type(sha256) is not str or _SHA256.fullmatch(sha256) is None:
        raise ValueError("invalid sha256")

    digest = hashlib.sha256()
    remaining = size
    while True:
        # Ask for one byte beyond the remainder so excess input is detected.
        chunk = _read_some(src, min(_CHUNK_BYTES, remaining + 1))
        if not chunk:
            break
        if len(chunk) > remaining:
            raise ValueError("input size mismatch")
        _write_all(dst, chunk)
        digest.update(chunk)
        remaining -= len(chunk)

    if remaining != 0:
        raise ValueError("input size mismatch")
    if digest.hexdigest() != sha256:
        raise ValueError("input digest mismatch")
    _flush(dst)


def _check_allowed(allowed):
    if type(allowed) is not list or len(allowed) > len(_METRICS):
        raise ValueError("invalid allowed metrics")
    for name in allowed:
        if type(name) is not str or name not in _METRICS:
            raise ValueError("invalid allowed metrics")
    if len(set(allowed)) != len(allowed):
        raise ValueError("invalid allowed metrics")


def _is_valid_metric(name, value):
    if name == "passed":
        return type(value) is bool
    return _is_int_between(value, 0, _INT_LIMITS[name])


def summary(record, allowed):
    """Return a new dict holding exactly the allowed, validated metrics.

    ``allowed`` is a duplicate-free list drawn from count, progress and passed.
    ``record`` must be a dict with exactly those keys. Any missing, extra or
    invalid item raises ValueError. Neither argument is modified.
    """
    _check_allowed(allowed)
    if type(record) is not dict or len(record) != len(allowed):
        raise ValueError("invalid record")
    for name in record:
        if type(name) is not str or name not in allowed:
            raise ValueError("invalid record")

    result = {}
    for name in allowed:
        value = record[name]
        if not _is_valid_metric(name, value):
            raise ValueError("invalid record")
        result[name] = value
    return result
