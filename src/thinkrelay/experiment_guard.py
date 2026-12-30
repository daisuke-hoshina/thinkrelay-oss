"""Pure resource-guard decision for a long-running CPU job.

This module only judges values supplied by the caller. It does not observe
the environment, verify ownership of a job, or stop anything.
"""

_MAX_INT = 2**63 - 1

_RESOURCE_KEYS = (
    "wall_ms",
    "cpu_ms",
    "memory_bytes",
    "output_bytes",
    "processes",
)
_TIME_KEYS = ("wall_ms", "cpu_ms")
_FLAG_KEYS = ("authorized", "fresh", "confined")

_LIMIT_KEYS = frozenset(_RESOURCE_KEYS)
_SAMPLE_KEYS = frozenset(_RESOURCE_KEYS + ("gpu",) + _FLAG_KEYS)


def _has_exact_keys(value, expected):
    if type(value) is not dict or len(value) != len(expected):
        return False
    # Check key types before any comparison so that no custom key code decides.
    for key in value:
        if type(key) is not str:
            return False
    return all(key in expected for key in value)


def _is_int_in_range(value, minimum):
    # Exact type check: rejects bool, float and int subclasses.
    return type(value) is int and minimum <= value <= _MAX_INT


def _is_safe(limits, sample, phase):
    if not _has_exact_keys(limits, _LIMIT_KEYS):
        return False
    if not _has_exact_keys(sample, _SAMPLE_KEYS):
        return False

    for key in _RESOURCE_KEYS:
        if not _is_int_in_range(limits[key], 1):
            return False
        if not _is_int_in_range(sample[key], 0):
            return False

    gpu = sample["gpu"]
    if type(gpu) is not str or gpu != "free":
        return False
    for key in _FLAG_KEYS:
        if sample[key] is not True:
            return False

    for key in _RESOURCE_KEYS:
        if sample[key] > limits[key]:
            return False
    # Time budgets must have something left: reaching the limit is unsafe.
    for key in _TIME_KEYS:
        if sample[key] >= limits[key]:
            return False

    if phase == "before":
        return sample["processes"] == 0
    return sample["processes"] >= 1


def decide(limits, sample, *, phase) -> str:
    """Return "start", "continue", "stop" or "hold".

    Safe input gives "start" for phase "before" and "continue" for phase
    "running". Anything else gives "stop" while running and "hold" otherwise,
    including when the phase itself is invalid.
    """
    if type(phase) is not str or phase not in ("before", "running"):
        return "hold"

    safe = _is_safe(limits, sample, phase)
    if phase == "running":
        return "continue" if safe else "stop"
    return "start" if safe else "hold"
