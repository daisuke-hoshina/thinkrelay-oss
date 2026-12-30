"""Independent specification tests for the experiment lifecycle predicates.

Run: /usr/bin/python3 -IBS tests/test_experiment_lifecycle.py

Only synthetic values are used. Nothing here sleeps, reads clocks, starts
processes, or touches a real sensor.
"""

import sys
import unittest
from collections import OrderedDict, UserDict
from pathlib import Path
from types import MappingProxyType

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from thinkrelay.experiment_guard import decide  # noqa: E402
from thinkrelay.experiment_resume import can_resume  # noqa: E402

INT_MAX = 2**63 - 1
ATTEMPT_MAX = 1_000_000
PLAN = "0123456789abcdef" * 4
CHECKPOINT = "fedcba9876543210" * 4
OTHER_SHA = "a" * 64
NOW = 1_000
EXPIRES = 2_000

SHARED_KEYS = ("job_id", "attempt", "plan_sha256", "checkpoint_sha256")
RESOURCE_KEYS = (
    "wall_ms",
    "cpu_ms",
    "memory_bytes",
    "output_bytes",
    "processes",
)
SAFE = {"before": "start", "running": "continue"}
UNSAFE = {"before": "hold", "running": "stop"}


class IntSub(int):
    pass


class StrSub(str):
    pass


class DictSub(dict):
    pass


class Hostile:
    """A value for which every comparison or conversion raises."""

    def _fail(self, *args):
        raise RuntimeError("synthetic hostile value")

    __eq__ = _fail
    __ne__ = _fail
    __lt__ = _fail
    __le__ = _fail
    __gt__ = _fail
    __ge__ = _fail
    __hash__ = _fail
    __bool__ = _fail
    __int__ = _fail
    __index__ = _fail
    __len__ = _fail
    __iter__ = _fail
    __str__ = _fail


def make_grant(**changes):
    value = {
        "job_id": "job-1",
        "attempt": 3,
        "plan_sha256": PLAN,
        "checkpoint_sha256": CHECKPOINT,
        "expires_at": EXPIRES,
        "approved": True,
        "consumed": False,
        "revoked": False,
    }
    value.update(changes)
    return value


def make_receipt(**changes):
    value = {
        "job_id": "job-1",
        "attempt": 3,
        "plan_sha256": PLAN,
        "checkpoint_sha256": CHECKPOINT,
        "state": "paused",
        "all_exited": True,
        "outcome_known": True,
        "checkpoint_complete": True,
    }
    value.update(changes)
    return value


def make_limits(**changes):
    value = {
        "wall_ms": 1_000,
        "cpu_ms": 2_000,
        "memory_bytes": 3_000,
        "output_bytes": 4_000,
        "processes": 5,
    }
    value.update(changes)
    return value


def make_sample(phase, **changes):
    value = {
        "wall_ms": 0,
        "cpu_ms": 0,
        "memory_bytes": 0,
        "output_bytes": 0,
        "processes": 1 if phase == "running" else 0,
        "gpu": "free",
        "authorized": True,
        "fresh": True,
        "confined": True,
    }
    value.update(changes)
    return value


def without(mapping, key):
    return {name: value for name, value in mapping.items() if name != key}


def with_key_replaced(mapping, old, new):
    return {(new if k == old else k): v for k, v in mapping.items()}


def bad_containers(valid):
    """Containers which are not exactly a built-in dict."""
    return (
        ("none", None),
        ("true", True),
        ("int", 1),
        ("text", "synthetic"),
        ("empty list", []),
        ("item list", list(valid.items())),
        ("item tuple", tuple(valid.items())),
        ("key set", set(valid)),
        ("object", object()),
        ("hostile", Hostile()),
        ("dict subclass", DictSub(valid)),
        ("ordered dict", OrderedDict(valid)),
        ("user dict", UserDict(valid)),
        ("mapping proxy", MappingProxyType(valid)),
    )


def bad_shapes(valid):
    """Built-in dicts whose key set or key types are wrong."""
    cases = [("empty", {})]
    for key in valid:
        cases.append((f"missing {key}", without(valid, key)))
        cases.append(
            (f"renamed {key}", with_key_replaced(valid, key, key.upper()))
        )
        cases.append(
            (f"bytes key {key}", with_key_replaced(valid, key, key.encode()))
        )
        cases.append(
            (f"str subclass key {key}",
             with_key_replaced(valid, key, StrSub(key)))
        )
    for label, extra in (
        ("text", "extra"),
        ("empty text", ""),
        ("int", 1),
        ("none", None),
        ("tuple", ("job_id",)),
    ):
        changed = dict(valid)
        changed[extra] = True
        cases.append((f"extra {label} key", changed))
    return cases


def not_exactly_true():
    return (
        ("false", False),
        ("none", None),
        ("one", 1),
        ("float one", 1.0),
        ("zero", 0),
        ("text", "True"),
        ("empty text", ""),
        ("list", [True]),
        ("hostile", Hostile()),
    )


def not_exactly_false():
    return (
        ("true", True),
        ("none", None),
        ("zero", 0),
        ("float zero", 0.0),
        ("one", 1),
        ("text", "False"),
        ("empty text", ""),
        ("empty list", []),
        ("hostile", Hostile()),
    )


class InputCheckMixin:
    @staticmethod
    def snapshot(value):
        return list(value.items()) if isinstance(value, dict) else None

    def assert_untouched(self, value, before):
        if before is None:
            return
        after = list(value.items())
        self.assertEqual(len(after), len(before), "input size changed")
        for (old_key, old_value), (new_key, new_value) in zip(before, after):
            self.assertTrue(old_key is new_key, "input keys changed")
            self.assertTrue(old_value is new_value, "input values changed")


class CanResumeTests(InputCheckMixin, unittest.TestCase):
    def check(self, expected, grant, receipt, now=NOW):
        grant_before = self.snapshot(grant)
        receipt_before = self.snapshot(receipt)
        result = can_resume(grant, receipt, now=now)
        self.assertIs(result, expected)
        self.assert_untouched(grant, grant_before)
        self.assert_untouched(receipt, receipt_before)

    def check_shared(self, expected, key, value):
        """Use the same value on both sides, so only its validity matters."""
        self.check(
            expected, make_grant(**{key: value}), make_receipt(**{key: value})
        )

    def test_valid_request(self):
        self.check(True, make_grant(), make_receipt())

    def test_key_order_is_irrelevant(self):
        self.check(
            True,
            dict(reversed(list(make_grant().items()))),
            dict(reversed(list(make_receipt().items()))),
        )

    def test_repeated_calls_do_not_consume_the_grant(self):
        grant = make_grant()
        receipt = make_receipt()
        for _ in range(3):
            self.check(True, grant, receipt)
        self.assertIs(grant["consumed"], False)

    def test_now_is_keyword_only(self):
        with self.assertRaises(TypeError):
            can_resume(make_grant(), make_receipt(), NOW)

    def test_time_boundaries(self):
        cases = (
            ("lowest", 0, 1, True),
            ("last valid second", EXPIRES - 1, EXPIRES, True),
            ("highest", INT_MAX - 1, INT_MAX, True),
            ("widest", 0, INT_MAX, True),
            ("both zero", 0, 0, False),
            ("exact expiry", EXPIRES, EXPIRES, False),
            ("expired", EXPIRES + 1, EXPIRES, False),
            ("both highest", INT_MAX, INT_MAX, False),
            ("negative now", -1, EXPIRES, False),
            ("both negative", -2, -1, False),
            ("expiry too large", NOW, INT_MAX + 1, False),
            ("both too large", INT_MAX + 1, INT_MAX + 2, False),
        )
        for label, now, expires, expected in cases:
            with self.subTest(case=label):
                self.check(
                    expected,
                    make_grant(expires_at=expires),
                    make_receipt(),
                    now=now,
                )

    def test_now_type(self):
        cases = (
            ("none", None),
            ("true", True),
            ("false", False),
            ("float", float(NOW)),
            ("nan", float("nan")),
            ("negative infinity", float("-inf")),
            ("text", str(NOW)),
            ("int subclass", IntSub(NOW)),
            ("list", [NOW]),
            ("hostile", Hostile()),
        )
        for label, now in cases:
            with self.subTest(case=label):
                self.check(False, make_grant(), make_receipt(), now=now)

    def test_expires_at_type(self):
        cases = (
            ("none", None, NOW),
            ("true", True, 0),
            ("float", float(EXPIRES), NOW),
            ("infinity", float("inf"), NOW),
            ("text", str(EXPIRES), NOW),
            ("int subclass", IntSub(EXPIRES), NOW),
            ("list", [EXPIRES], NOW),
            ("hostile", Hostile(), NOW),
        )
        for label, expires, now in cases:
            with self.subTest(case=label):
                self.check(
                    False,
                    make_grant(expires_at=expires),
                    make_receipt(),
                    now=now,
                )

    def test_unapproved(self):
        for label, value in not_exactly_true():
            with self.subTest(case=label):
                self.check(False, make_grant(approved=value), make_receipt())

    def test_consumed_or_revoked(self):
        for key in ("consumed", "revoked"):
            for label, value in not_exactly_false():
                with self.subTest(key=key, case=label):
                    self.check(
                        False, make_grant(**{key: value}), make_receipt()
                    )

    def test_receipt_flags(self):
        # Not all exited, unknown outcome, or an incomplete checkpoint.
        for key in ("all_exited", "outcome_known", "checkpoint_complete"):
            for label, value in not_exactly_true():
                with self.subTest(key=key, case=label):
                    self.check(
                        False, make_grant(), make_receipt(**{key: value})
                    )

    def test_state(self):
        cases = (
            ("running", "running"),
            ("unknown", "unknown"),
            ("completed", "completed"),
            ("failed", "failed"),
            ("empty", ""),
            ("upper", "PAUSED"),
            ("trailing newline", "paused\n"),
            ("leading space", " paused"),
            ("bytes", b"paused"),
            ("str subclass", StrSub("paused")),
            ("none", None),
            ("true", True),
            ("list", ["paused"]),
            ("hostile", Hostile()),
        )
        for label, state in cases:
            with self.subTest(case=label):
                self.check(False, make_grant(), make_receipt(state=state))

    def test_shared_field_mismatch(self):
        cases = (
            ("job_id", "job-2"),
            ("attempt", 2),
            ("attempt", 4),
            ("plan_sha256", OTHER_SHA),
            ("checkpoint_sha256", OTHER_SHA),
            ("plan_sha256", PLAN[:-1] + "0"),
            ("checkpoint_sha256", CHECKPOINT[:-1] + "1"),
        )
        for key, value in cases:
            with self.subTest(key=key, side="grant"):
                self.check(False, make_grant(**{key: value}), make_receipt())
            with self.subTest(key=key, side="receipt"):
                self.check(False, make_grant(), make_receipt(**{key: value}))

    def test_plan_and_checkpoint_are_not_interchangeable(self):
        self.check(
            False,
            make_grant(),
            make_receipt(plan_sha256=CHECKPOINT, checkpoint_sha256=PLAN),
        )

    def test_valid_job_ids(self):
        for value in (
            "a",
            "z",
            "a0",
            "a-",
            "a_",
            "a0_-z9",
            "a" * 48,
            "a" + "-" * 47,
        ):
            with self.subTest(length=len(value), value=value):
                self.check_shared(True, "job_id", value)

    def test_invalid_job_ids(self):
        cases = (
            ("empty", ""),
            ("too long", "a" * 49),
            ("upper first", "Job"),
            ("upper later", "jOb"),
            ("digit first", "1job"),
            ("dash first", "-job"),
            ("underscore first", "_job"),
            ("space", "job 1"),
            ("dot", "job.1"),
            ("slash", "job/1"),
            ("leading space", " job"),
            ("trailing newline", "job\n"),
            ("embedded newline", "job\nother"),
            ("nul", "job\x00"),
            ("accented", "job\u00e9"),
            ("full width digit", "job\uff11"),
            ("arabic digit", "job\u0661"),
            ("bytes", b"job"),
            ("str subclass", StrSub("job-1")),
            ("none", None),
            ("int", 1),
            ("list", ["job-1"]),
        )
        for label, value in cases:
            with self.subTest(case=label):
                self.check_shared(False, "job_id", value)

    def test_attempt_boundaries_and_types(self):
        cases = (
            ("lowest", 1, True),
            ("highest", ATTEMPT_MAX, True),
            ("zero", 0, False),
            ("negative", -1, False),
            ("too large", ATTEMPT_MAX + 1, False),
            ("huge", 10**100, False),
            ("true", True, False),
            ("false", False, False),
            ("float", 3.0, False),
            ("nan", float("nan"), False),
            ("text", "3", False),
            ("int subclass", IntSub(3), False),
            ("none", None, False),
            ("list", [3], False),
        )
        for label, value, expected in cases:
            with self.subTest(case=label):
                self.check_shared(expected, "attempt", value)

    def test_equal_values_of_wrong_type_on_one_side(self):
        cases = (
            ("attempt true", "attempt", 1, True),
            ("attempt float", "attempt", 3, 3.0),
            ("attempt subclass", "attempt", 3, IntSub(3)),
            ("job subclass", "job_id", "job-1", StrSub("job-1")),
            ("plan subclass", "plan_sha256", PLAN, StrSub(PLAN)),
            (
                "checkpoint subclass",
                "checkpoint_sha256",
                CHECKPOINT,
                StrSub(CHECKPOINT),
            ),
        )
        for label, key, good, bad in cases:
            with self.subTest(case=label, side="grant"):
                self.check(
                    False,
                    make_grant(**{key: bad}),
                    make_receipt(**{key: good}),
                )
            with self.subTest(case=label, side="receipt"):
                self.check(
                    False,
                    make_grant(**{key: good}),
                    make_receipt(**{key: bad}),
                )

    def test_hostile_shared_values(self):
        for key in SHARED_KEYS:
            hostile = Hostile()
            with self.subTest(key=key, side="grant"):
                self.check(False, make_grant(**{key: hostile}), make_receipt())
            with self.subTest(key=key, side="receipt"):
                self.check(False, make_grant(), make_receipt(**{key: hostile}))
            with self.subTest(key=key, side="both"):
                self.check_shared(False, key, hostile)

    def test_digest_format(self):
        cases = (
            ("digits", "0" * 64, True),
            ("letters", "f" * 64, True),
            ("empty", "", False),
            ("short", "a" * 63, False),
            ("long", "a" * 65, False),
            ("upper", "A" * 64, False),
            ("one upper", "a" * 63 + "F", False),
            ("non hex", "a" * 63 + "g", False),
            ("prefix", "0x" + "a" * 62, False),
            ("newline inside length", "a" * 63 + "\n", False),
            ("trailing newline", "a" * 64 + "\n", False),
            ("leading space", " " + "a" * 63, False),
            ("full width digits", "\uff10" * 64, False),
            ("bytes", b"a" * 64, False),
            ("str subclass", StrSub("a" * 64), False),
            ("none", None, False),
            ("int", 0, False),
            ("list", ["a"] * 64, False),
        )
        for key in ("plan_sha256", "checkpoint_sha256"):
            for label, value, expected in cases:
                with self.subTest(key=key, case=label):
                    self.check_shared(expected, key, value)

    def test_wrong_containers(self):
        for label, value in bad_containers(make_grant()):
            with self.subTest(argument="grant", case=label):
                self.check(False, value, make_receipt())
        for label, value in bad_containers(make_receipt()):
            with self.subTest(argument="receipt", case=label):
                self.check(False, make_grant(), value)

    def test_wrong_keys(self):
        for label, value in bad_shapes(make_grant()):
            with self.subTest(argument="grant", case=label):
                self.check(False, value, make_receipt())
        for label, value in bad_shapes(make_receipt()):
            with self.subTest(argument="receipt", case=label):
                self.check(False, make_grant(), value)

    def test_shared_key_missing_from_both(self):
        for key in SHARED_KEYS:
            with self.subTest(key=key):
                self.check(
                    False,
                    without(make_grant(), key),
                    without(make_receipt(), key),
                )

    def test_swapped_arguments(self):
        self.check(False, make_receipt(), make_grant())


class DecideTests(InputCheckMixin, unittest.TestCase):
    def check(self, expected, limits, sample, phase):
        limits_before = self.snapshot(limits)
        sample_before = self.snapshot(sample)
        result = decide(limits, sample, phase=phase)
        self.assertIs(type(result), str)
        self.assertEqual(result, expected)
        self.assert_untouched(limits, limits_before)
        self.assert_untouched(sample, sample_before)

    def test_safe_samples(self):
        for phase, expected in SAFE.items():
            with self.subTest(phase=phase):
                self.check(expected, make_limits(), make_sample(phase), phase)

    def test_key_order_is_irrelevant(self):
        for phase, expected in SAFE.items():
            with self.subTest(phase=phase):
                self.check(
                    expected,
                    dict(reversed(list(make_limits().items()))),
                    dict(reversed(list(make_sample(phase).items()))),
                    phase,
                )

    def test_phase_is_keyword_only(self):
        with self.assertRaises(TypeError):
            decide(make_limits(), make_sample("before"), "before")

    def test_time_limits_are_exclusive(self):
        limits = make_limits()
        for phase in SAFE:
            for key in ("wall_ms", "cpu_ms"):
                for offset, table in ((-1, SAFE), (0, UNSAFE), (1, UNSAFE)):
                    with self.subTest(phase=phase, key=key, offset=offset):
                        sample = make_sample(
                            phase, **{key: limits[key] + offset}
                        )
                        self.check(table[phase], limits, sample, phase)

    def test_size_limits_are_inclusive(self):
        limits = make_limits()
        for phase in SAFE:
            for key in ("memory_bytes", "output_bytes"):
                for offset, table in ((-1, SAFE), (0, SAFE), (1, UNSAFE)):
                    with self.subTest(phase=phase, key=key, offset=offset):
                        sample = make_sample(
                            phase, **{key: limits[key] + offset}
                        )
                        self.check(table[phase], limits, sample, phase)

    def test_all_resources_at_highest_safe_value(self):
        limits = make_limits()
        for phase, expected in SAFE.items():
            sample = make_sample(
                phase,
                wall_ms=limits["wall_ms"] - 1,
                cpu_ms=limits["cpu_ms"] - 1,
                memory_bytes=limits["memory_bytes"],
                output_bytes=limits["output_bytes"],
                processes=limits["processes"] if phase == "running" else 0,
            )
            with self.subTest(phase=phase):
                self.check(expected, limits, sample, phase)

    def test_process_count(self):
        cases = (
            ("before", 0, "start"),
            ("before", 1, "hold"),
            ("before", 5, "hold"),
            ("before", 6, "hold"),
            ("running", 0, "stop"),
            ("running", 1, "continue"),
            ("running", 5, "continue"),
            ("running", 6, "stop"),
        )
        for phase, processes, expected in cases:
            with self.subTest(phase=phase, processes=processes):
                self.check(
                    expected,
                    make_limits(processes=5),
                    make_sample(phase, processes=processes),
                    phase,
                )

    def test_lowest_limits(self):
        limits = dict.fromkeys(RESOURCE_KEYS, 1)
        for phase, expected in SAFE.items():
            with self.subTest(phase=phase):
                self.check(
                    expected,
                    limits,
                    make_sample(phase, memory_bytes=1, output_bytes=1),
                    phase,
                )

    def test_highest_limits(self):
        limits = dict.fromkeys(RESOURCE_KEYS, INT_MAX)
        for phase, expected in SAFE.items():
            changes = {
                "wall_ms": INT_MAX - 1,
                "cpu_ms": INT_MAX - 1,
                "memory_bytes": INT_MAX,
                "output_bytes": INT_MAX,
            }
            if phase == "running":
                changes["processes"] = INT_MAX
            with self.subTest(phase=phase):
                self.check(
                    expected, limits, make_sample(phase, **changes), phase
                )

    def test_gpu_contention_and_unknown_sensor(self):
        cases = (
            ("busy", "busy"),
            ("unknown", "unknown"),
            ("other", "available"),
            ("empty", ""),
            ("upper", "FREE"),
            ("trailing newline", "free\n"),
            ("leading space", " free"),
            ("bytes", b"free"),
            ("str subclass", StrSub("free")),
            ("none", None),
            ("true", True),
            ("list", ["free"]),
            ("hostile", Hostile()),
        )
        for phase, expected in UNSAFE.items():
            for label, gpu in cases:
                with self.subTest(phase=phase, case=label):
                    self.check(
                        expected,
                        make_limits(),
                        make_sample(phase, gpu=gpu),
                        phase,
                    )

    def test_monitoring_flags(self):
        for phase, expected in UNSAFE.items():
            for key in ("authorized", "fresh", "confined"):
                for label, value in not_exactly_true():
                    with self.subTest(phase=phase, key=key, case=label):
                        self.check(
                            expected,
                            make_limits(),
                            make_sample(phase, **{key: value}),
                            phase,
                        )

    def test_invalid_limit_values(self):
        # The minimal samples fit even a limit of one, so True and similar
        # values are rejected because of their type, not a resource excess.
        cases = (
            ("zero", 0),
            ("negative", -1),
            ("too large", INT_MAX + 1),
            ("true", True),
            ("false", False),
            ("float", 1000.0),
            ("infinity", float("inf")),
            ("nan", float("nan")),
            ("text", "1000"),
            ("int subclass", IntSub(1000)),
            ("none", None),
            ("list", [1000]),
            ("hostile", Hostile()),
        )
        for phase, expected in UNSAFE.items():
            for key in RESOURCE_KEYS:
                for label, value in cases:
                    with self.subTest(phase=phase, key=key, case=label):
                        self.check(
                            expected,
                            make_limits(**{key: value}),
                            make_sample(phase),
                            phase,
                        )

    def test_invalid_sample_values(self):
        limits = dict.fromkeys(RESOURCE_KEYS, INT_MAX)
        for phase, expected in UNSAFE.items():
            for key in RESOURCE_KEYS:
                good = make_sample(phase)[key]
                cases = (
                    ("negative", -1),
                    ("too large", INT_MAX + 1),
                    ("equal bool", bool(good)),
                    ("true", True),
                    ("false", False),
                    ("equal float", float(good)),
                    ("nan", float("nan")),
                    ("negative infinity", float("-inf")),
                    ("text", str(good)),
                    ("int subclass", IntSub(good)),
                    ("none", None),
                    ("list", [good]),
                    ("hostile", Hostile()),
                )
                for label, value in cases:
                    with self.subTest(phase=phase, key=key, case=label):
                        self.check(
                            expected,
                            limits,
                            make_sample(phase, **{key: value}),
                            phase,
                        )

    def test_wrong_containers(self):
        for phase, expected in UNSAFE.items():
            for label, value in bad_containers(make_limits()):
                with self.subTest(phase=phase, argument="limits", case=label):
                    self.check(expected, value, make_sample(phase), phase)
            for label, value in bad_containers(make_sample(phase)):
                with self.subTest(phase=phase, argument="sample", case=label):
                    self.check(expected, make_limits(), value, phase)
            with self.subTest(phase=phase, argument="both"):
                self.check(expected, None, None, phase)

    def test_wrong_keys(self):
        for phase, expected in UNSAFE.items():
            for label, value in bad_shapes(make_limits()):
                with self.subTest(phase=phase, argument="limits", case=label):
                    self.check(expected, value, make_sample(phase), phase)
            for label, value in bad_shapes(make_sample(phase)):
                with self.subTest(phase=phase, argument="sample", case=label):
                    self.check(expected, make_limits(), value, phase)

    def test_swapped_arguments(self):
        for phase, expected in UNSAFE.items():
            with self.subTest(phase=phase):
                self.check(expected, make_sample(phase), make_limits(), phase)

    def test_invalid_phase_holds(self):
        cases = (
            ("empty", ""),
            ("upper before", "BEFORE"),
            ("title running", "Running"),
            ("trailing newline", "running\n"),
            ("trailing space", "before "),
            ("after", "after"),
            ("result word", "start"),
            ("bytes", b"running"),
            ("none", None),
            ("true", True),
            ("int", 1),
            ("list", ["running"]),
            ("dict", {}),
            ("object", object()),
            ("hostile", Hostile()),
        )
        for label, phase in cases:
            for shape in SAFE:
                with self.subTest(case=label, sample=shape):
                    self.check(
                        "hold", make_limits(), make_sample(shape), phase
                    )
            with self.subTest(case=label, sample="busy"):
                self.check(
                    "hold",
                    make_limits(),
                    make_sample("running", gpu="busy"),
                    phase,
                )
            with self.subTest(case=label, sample="invalid"):
                self.check("hold", None, None, phase)

    def test_phase_subclass_never_permits_work(self):
        # The specification fixes that this is not safe, but does not say
        # whether a derived "running" counts as running for the fallback.
        for phase in SAFE:
            with self.subTest(phase=phase):
                result = decide(
                    make_limits(), make_sample(phase), phase=StrSub(phase)
                )
                self.assertIs(type(result), str)
                self.assertIn(result, ("hold", "stop"))

    def test_multiple_problems_keep_the_fixed_result(self):
        for phase, expected in UNSAFE.items():
            with self.subTest(phase=phase):
                self.check(
                    expected,
                    make_limits(),
                    make_sample(
                        phase,
                        wall_ms=INT_MAX,
                        memory_bytes=INT_MAX,
                        gpu="unknown",
                        authorized=False,
                        fresh=False,
                        confined=False,
                    ),
                    phase,
                )


if __name__ == "__main__":
    unittest.main()
