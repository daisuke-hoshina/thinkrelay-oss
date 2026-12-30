"""Independent contract tests for the approved short CPU experiment modules.

Run directly:
    /usr/bin/python3 -IBS tests/test_experiment_contract.py

Only synthetic values and in-memory streams are used.
"""

import copy
import hashlib
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from thinkrelay.experiment_io import copy_checked, summary  # noqa: E402
from thinkrelay.experiment_policy import freeze_job, match_job  # noqa: E402

MARKER = "SYNTHETICMARKER"
MAX_READ = 65536
HEX_A = "a" * 64
HEX_B = "b" * 64
HEX_C = "0123456789abcdef" * 4

BAD_DIGESTS = (
    "",
    "a" * 63,
    "a" * 65,
    "A" * 64,
    "g" * 64,
    "a" * 64 + "\n",
    " " + "a" * 63,
    "\uff11" * 64,
    b"a" * 64,
    None,
    0,
    ["a" * 64],
)

BAD_METRICS = (
    None,
    "count",
    ("count",),
    {"count"},
    {"count": 1},
    ["count", "count"],
    ["progress", "passed", "progress"],
    ["stdout"],
    ["Count"],
    ["count\n"],
    [""],
    [None],
    [1],
    [True],
    [b"count"],
    [["count"]],
    [{}],
)


def make_spec(**changes):
    spec = {
        "job_id": "job-1",
        "runtime_sha256": HEX_A,
        "program_sha256": HEX_B,
        "input_sha256": HEX_C,
        "argv": ["alpha", "beta.2", "3"],
        "input_size": 1024,
        "wall_seconds": 30,
        "memory_mib": 256,
        "output_bytes": 4096,
        "metrics": ["count", "progress", "passed"],
    }
    spec.update(changes)
    return spec


def canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def digest(data):
    return hashlib.sha256(data).hexdigest()


class DictSubclass(dict):
    pass


class RecordingSource(io.BytesIO):
    """Memory source that records read sizes and can return short reads."""

    def __init__(self, data, step=None):
        super().__init__(data)
        self.step = step
        self.requests = []
        self.last_result = None

    def read(self, size=None):
        self.requests.append(size)
        if type(size) is not int or size < 0:
            result = super().read()
        elif self.step is None:
            result = super().read(size)
        else:
            result = super().read(min(size, self.step))
        self.last_result = result
        return result


class ScriptedSource(io.BytesIO):
    """Memory source returning prepared results; exceptions are raised."""

    def __init__(self, results):
        super().__init__()
        self.results = list(results)

    def read(self, size=None):
        if not self.results:
            return b""
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


class FaultyDestination(io.BytesIO):
    """Memory destination that misbehaves on one numbered write call."""

    def __init__(self, fault, on_call=1):
        super().__init__()
        self.fault = fault
        self.on_call = on_call
        self.calls = 0

    def write(self, data):
        self.calls += 1
        if self.calls != self.on_call:
            return super().write(data)
        if self.fault == "short":
            return super().write(bytes(data)[:-1])
        if self.fault == "zero":
            return 0
        if self.fault == "none":
            return None
        raise OSError(MARKER)


class ContractCase(unittest.TestCase):
    def assert_rejected(self, function, *args, **kwargs):
        with self.assertRaises(ValueError) as caught:
            function(*args, **kwargs)
        error = caught.exception
        self.assertNotIn(MARKER, str(error))
        self.assertNotIn(MARKER, repr(error))
        self.assertNotIn(MARKER, repr(error.args))


class FreezeJobTests(ContractCase):
    def test_exact_canonical_bytes(self):
        expected = (
            '{"argv":["alpha","beta.2","3"],'
            '"input_sha256":"' + HEX_C + '",'
            '"input_size":1024,'
            '"job_id":"job-1",'
            '"memory_mib":256,'
            '"metrics":["count","progress","passed"],'
            '"output_bytes":4096,'
            '"program_sha256":"' + HEX_B + '",'
            '"runtime_sha256":"' + HEX_A + '",'
            '"wall_seconds":30}'
        ).encode("utf-8")
        result = freeze_job(make_spec())
        self.assertIs(type(result), bytes)
        self.assertEqual(result, expected)

    def test_key_insertion_order_is_irrelevant(self):
        spec = make_spec()
        reordered = dict(reversed(list(spec.items())))
        self.assertEqual(freeze_job(spec), freeze_job(reordered))

    def test_list_order_is_preserved(self):
        spec = make_spec(argv=["z", "a", "z"], metrics=["passed", "count"])
        decoded = json.loads(freeze_job(spec))
        self.assertEqual(decoded["argv"], ["z", "a", "z"])
        self.assertEqual(decoded["metrics"], ["passed", "count"])

    def test_accepted_boundaries(self):
        changes = (
            {"job_id": "a"},
            {"job_id": "a" + "0" * 47},
            {"job_id": "z_9-"},
            {"argv": []},
            {"argv": ["x"] * 8},
            {"argv": ["a" * 64]},
            {"argv": ["_", "0", "A", "a-b_c.d"]},
            {"input_size": 0},
            {"input_size": 2**40},
            {"wall_seconds": 1},
            {"wall_seconds": 60},
            {"memory_mib": 16},
            {"memory_mib": 512},
            {"output_bytes": 1},
            {"output_bytes": 1048576},
            {"metrics": []},
            {"metrics": ["progress"]},
        )
        for change in changes:
            with self.subTest(change=change):
                spec = make_spec(**change)
                self.assertEqual(freeze_job(spec), canonical(spec))

    def test_input_is_not_modified(self):
        spec = make_spec()
        before = copy.deepcopy(spec)
        freeze_job(spec)
        self.assertEqual(spec, before)
        self.assertEqual(list(spec), list(before))

        invalid = make_spec(argv=["ok", "not ok"], metrics=["passed", "passed"])
        before = copy.deepcopy(invalid)
        self.assert_rejected(freeze_job, invalid)
        self.assertEqual(invalid, before)

    def test_spec_must_be_builtin_dict(self):
        values = (
            None,
            [],
            "{}",
            b"{}",
            1,
            list(make_spec().items()),
            DictSubclass(make_spec()),
        )
        for value in values:
            with self.subTest(kind=type(value).__name__):
                self.assert_rejected(freeze_job, value)

    def test_every_key_is_required(self):
        self.assert_rejected(freeze_job, {})
        for key in make_spec():
            with self.subTest(key=key):
                spec = make_spec()
                del spec[key]
                self.assert_rejected(freeze_job, spec)

    def test_extra_keys_are_rejected(self):
        for key in ("log", "command", MARKER, 1, None, b"job_id"):
            with self.subTest(key=key):
                spec = make_spec()
                spec[key] = MARKER
                self.assert_rejected(freeze_job, spec)

    def test_replaced_key_is_rejected(self):
        spec = make_spec()
        spec["wall_second"] = spec.pop("wall_seconds")
        self.assert_rejected(freeze_job, spec)

    def test_invalid_job_ids(self):
        values = (
            "",
            "A",
            "1job",
            "-job",
            "_job",
            "jobA",
            "job.1",
            "job 1",
            "job/1",
            "job\n",
            "\njob",
            "job\u00e9",
            "job\uff11",
            "a" * 49,
            MARKER,
            b"job-1",
            None,
            1,
            True,
            ["job-1"],
        )
        for value in values:
            with self.subTest(value=value):
                self.assert_rejected(freeze_job, make_spec(job_id=value))

    def test_invalid_digests(self):
        for key in ("runtime_sha256", "program_sha256", "input_sha256"):
            for value in BAD_DIGESTS + (MARKER,):
                with self.subTest(key=key, value=value):
                    self.assert_rejected(freeze_job, make_spec(**{key: value}))

    def test_invalid_argv(self):
        values = (
            None,
            "alpha",
            ("alpha",),
            {"alpha"},
            ["x"] * 9,
            [""],
            ["-c"],
            [".hidden"],
            ["../x"],
            ["a/b"],
            ["a b"],
            ["a;b"],
            ["a=b"],
            ["a\n"],
            ["a\x00"],
            ["\u00e9"],
            ["a\uff11"],
            ["a" * 65],
            ["ok", MARKER + " !"],
            [b"alpha"],
            [None],
            [1],
            [True],
            [["alpha"]],
        )
        for value in values:
            with self.subTest(value=value):
                self.assert_rejected(freeze_job, make_spec(argv=value))

    def test_invalid_integers(self):
        ranges = {
            "input_size": (0, 2**40),
            "wall_seconds": (1, 60),
            "memory_mib": (16, 512),
            "output_bytes": (1, 1048576),
        }
        for key, (low, high) in ranges.items():
            values = (
                low - 1,
                high + 1,
                -1,
                True,
                False,
                float(high),
                float("nan"),
                float("inf"),
                str(high),
                MARKER,
                None,
                [high],
            )
            for value in values:
                with self.subTest(key=key, value=value):
                    self.assert_rejected(freeze_job, make_spec(**{key: value}))

    def test_invalid_metrics(self):
        for value in BAD_METRICS + ([MARKER],):
            with self.subTest(value=value):
                self.assert_rejected(freeze_job, make_spec(metrics=value))


class MatchJobTests(ContractCase):
    def setUp(self):
        self.approved = freeze_job(make_spec())

    def test_exact_match(self):
        self.assertIs(match_job(self.approved, make_spec(), "job-1"), True)
        reordered = dict(reversed(list(make_spec().items())))
        self.assertIs(match_job(self.approved, reordered, "job-1"), True)

    def test_empty_lists_match(self):
        spec = make_spec(argv=[], metrics=[])
        self.assertIs(match_job(freeze_job(spec), spec, "job-1"), True)

    def test_any_changed_condition_is_refused(self):
        changes = (
            {"job_id": "job-2"},
            {"runtime_sha256": HEX_B},
            {"program_sha256": HEX_A},
            {"input_sha256": HEX_A},
            {"argv": ["beta.2", "alpha", "3"]},
            {"argv": ["alpha", "beta.2"]},
            {"argv": ["alpha", "beta.2", "3", "4"]},
            {"argv": ["alpha", "beta.2", "4"]},
            {"input_size": 1025},
            {"wall_seconds": 31},
            {"wall_seconds": 29},
            {"memory_mib": 257},
            {"output_bytes": 4097},
            {"metrics": ["count", "progress"]},
            {"metrics": ["progress", "count", "passed"]},
            {"metrics": []},
        )
        for change in changes:
            with self.subTest(change=change):
                actual = make_spec(**change)
                freeze_job(actual)  # The changed job is itself well formed.
                self.assertIs(match_job(self.approved, actual, "job-1"), False)

    def test_requested_id_must_match(self):
        for job_id in ("job-2", "job-", "job-1\n", "JOB-1", ""):
            with self.subTest(job_id=job_id):
                self.assertIs(
                    match_job(self.approved, make_spec(), job_id), False
                )

    def test_other_job_cannot_use_approval(self):
        actual = make_spec(job_id="job-2")
        self.assertIs(match_job(self.approved, actual, "job-2"), False)

    def test_malformed_requested_id_returns_false(self):
        for job_id in (None, 1, True, b"job-1", ["job-1"], {}):
            with self.subTest(job_id=job_id):
                self.assertIs(
                    match_job(self.approved, make_spec(), job_id), False
                )

    def test_malformed_approval_returns_false(self):
        values = (
            None,
            b"",
            b"{}",
            b"\xff",
            1,
            make_spec(),
            self.approved.decode("utf-8"),
            bytearray(self.approved),
            self.approved + b"\n",
            self.approved[:-1],
            json.dumps(make_spec(), sort_keys=True).encode("utf-8"),
        )
        for value in values:
            with self.subTest(kind=type(value).__name__):
                self.assertIs(match_job(value, make_spec(), "job-1"), False)

    def test_malformed_actual_returns_false(self):
        missing = make_spec()
        del missing["argv"]
        extra = make_spec(log=MARKER)
        non_string_key = make_spec()
        non_string_key[1] = 1
        values = (
            None,
            [],
            {},
            self.approved,
            DictSubclass(make_spec()),
            missing,
            extra,
            non_string_key,
            make_spec(argv=("alpha", "beta.2", "3")),
            make_spec(metrics=[["count"]]),
            make_spec(wall_seconds=30.0),
            make_spec(job_id=None),
        )
        for value in values:
            with self.subTest(kind=type(value).__name__):
                self.assertIs(match_job(self.approved, value, "job-1"), False)

    def test_equal_but_differently_typed_values_are_refused(self):
        approved = freeze_job(make_spec(wall_seconds=1))
        for value in (True, 1.0):
            with self.subTest(value=value):
                actual = make_spec(wall_seconds=value)
                self.assertIs(match_job(approved, actual, "job-1"), False)

    def test_invalid_spec_never_matches_its_own_json(self):
        for change in ({"wall_seconds": 61}, {"argv": ["-c"]}, {"log": "x"}):
            with self.subTest(change=change):
                spec = make_spec(**change)
                self.assertIs(match_job(canonical(spec), spec, "job-1"), False)

    def test_input_is_not_modified(self):
        for change in ({}, {"wall_seconds": 31}, {"wall_seconds": 61}):
            with self.subTest(change=change):
                actual = make_spec(**change)
                before = copy.deepcopy(actual)
                match_job(self.approved, actual, "job-1")
                self.assertEqual(actual, before)


class CopyCheckedTests(ContractCase):
    def assert_copied(self, data, step=None):
        source = RecordingSource(data, step)
        target = io.BytesIO()
        result = copy_checked(
            source, target, size=len(data), sha256=digest(data)
        )
        self.assertIsNone(result)
        self.assertFalse(source.closed)
        self.assertFalse(target.closed)
        self.assertEqual(target.getvalue(), data)
        self.assertTrue(source.requests)
        for request in source.requests:
            self.assertIs(type(request), int)
            self.assertGreaterEqual(request, 1)
            self.assertLessEqual(request, MAX_READ)
        self.assertEqual(source.last_result, b"")

    def test_copies_across_chunk_boundaries(self):
        for length in (0, 1, MAX_READ - 1, MAX_READ, MAX_READ + 1, 200000):
            with self.subTest(length=length):
                pattern = bytes(range(251))
                data = (pattern * (length // len(pattern) + 1))[:length]
                self.assert_copied(data)

    def test_accepts_short_reads(self):
        for step in (1, 3, 100):
            with self.subTest(step=step):
                self.assert_copied(bytes(range(256)) * 2, step)
        self.assert_copied(b"q" * (MAX_READ * 2 + 5), 40000)

    def test_length_mismatch_is_rejected(self):
        data = b"synthetic-input"
        cases = (
            (data, len(data) - 1, digest(data)),
            # Matching prefix: only a check up to EOF can detect the excess.
            (data, len(data) - 1, digest(data[:-1])),
            (data, 0, digest(b"")),
            (data, len(data) + 1, digest(data)),
            (data, 2**40, digest(data)),
            (b"", 1, digest(b"")),
            (b"x" * (MAX_READ + 1), MAX_READ, digest(b"x" * MAX_READ)),
            (b"x" * (MAX_READ * 3), 10, digest(b"x" * 10)),
        )
        for index, (content, size, sha256) in enumerate(cases):
            for step in (None, 7000):
                with self.subTest(index=index, step=step):
                    self.assert_rejected(
                        copy_checked,
                        RecordingSource(content, step),
                        io.BytesIO(),
                        size=size,
                        sha256=sha256,
                    )

    def test_digest_mismatch_is_rejected(self):
        data = (MARKER + "-data").encode("ascii")
        changed = data[:-1] + b"X"
        for content, sha256 in ((changed, digest(data)), (b"", HEX_A)):
            with self.subTest(length=len(content)):
                self.assert_rejected(
                    copy_checked,
                    io.BytesIO(content),
                    io.BytesIO(),
                    size=len(content),
                    sha256=sha256,
                )

    def test_invalid_size_is_rejected(self):
        values = (
            -1,
            2**40 + 1,
            True,
            1.0,
            float("nan"),
            "1",
            MARKER,
            None,
            [1],
        )
        for value in values:
            with self.subTest(value=value):
                self.assert_rejected(
                    copy_checked,
                    io.BytesIO(b"x"),
                    io.BytesIO(),
                    size=value,
                    sha256=digest(b"x"),
                )
        self.assert_rejected(
            copy_checked,
            io.BytesIO(b""),
            io.BytesIO(),
            size=False,
            sha256=digest(b""),
        )

    def test_invalid_digest_format_is_rejected(self):
        data = b"x"
        valid = digest(data)
        values = BAD_DIGESTS + (
            valid.upper(),
            valid + "\n",
            valid.encode("ascii"),
            MARKER,
        )
        for value in values:
            with self.subTest(value=value):
                self.assert_rejected(
                    copy_checked,
                    io.BytesIO(data),
                    io.BytesIO(),
                    size=len(data),
                    sha256=value,
                )

    def test_size_and_digest_are_keyword_only(self):
        with self.assertRaises(TypeError):
            copy_checked(io.BytesIO(b"x"), io.BytesIO(), 1, digest(b"x"))

    def test_non_bytes_reads_are_rejected(self):
        scripts = (
            ["abc"],
            [bytearray(b"abc")],
            [memoryview(b"abc")],
            [[97, 98, 99]],
            [None],
            [b"ab", "c"],
            [b"abc", None],
            [b"abc", ""],
            [b"abc", bytearray()],
        )
        for index, script in enumerate(scripts):
            with self.subTest(index=index):
                self.assert_rejected(
                    copy_checked,
                    ScriptedSource(script),
                    io.BytesIO(),
                    size=3,
                    sha256=digest(b"abc"),
                )

    def test_read_failure_is_rejected(self):
        for prefix in ([], [b"ab"], [b"abc"]):
            with self.subTest(prefix=prefix):
                source = ScriptedSource(prefix + [OSError(MARKER)])
                target = io.BytesIO()
                self.assert_rejected(
                    copy_checked,
                    source,
                    target,
                    size=3,
                    sha256=digest(b"abc"),
                )
                self.assertFalse(source.closed)
                self.assertFalse(target.closed)

    def test_write_failure_and_short_write_are_rejected(self):
        data = b"w" * 300
        for fault in ("short", "zero", "none", "error"):
            for on_call in (1, 2):
                with self.subTest(fault=fault, on_call=on_call):
                    source = ScriptedSource(
                        [data[:100], data[100:200], data[200:]]
                    )
                    target = FaultyDestination(fault, on_call)
                    self.assert_rejected(
                        copy_checked,
                        source,
                        target,
                        size=len(data),
                        sha256=digest(data),
                    )
                    self.assertFalse(source.closed)
                    self.assertFalse(target.closed)

    def test_handles_stay_open_after_validation_failure(self):
        source = io.BytesIO(b"abc")
        target = io.BytesIO()
        self.assert_rejected(
            copy_checked, source, target, size=3, sha256=HEX_A
        )
        self.assertFalse(source.closed)
        self.assertFalse(target.closed)


class SummaryTests(ContractCase):
    ALL = ["count", "progress", "passed"]

    def test_returns_equal_new_dict(self):
        record = {"count": 3, "progress": 50, "passed": True}
        result = summary(record, list(self.ALL))
        self.assertIs(type(result), dict)
        self.assertEqual(result, record)
        self.assertIsNot(result, record)
        result["count"] = 4
        self.assertEqual(record["count"], 3)

    def test_accepts_subsets_and_boundaries(self):
        records = (
            {"count": 0},
            {"count": 1000000},
            {"progress": 0},
            {"progress": 100},
            {"passed": True},
            {"passed": False},
            {"passed": False, "count": 1},
        )
        for record in records:
            with self.subTest(record=record):
                result = summary(record, list(record))
                self.assertEqual(result, record)
                for key, value in record.items():
                    self.assertIs(type(result[key]), type(value))

    def test_allowed_order_does_not_affect_acceptance(self):
        record = {"count": 1, "progress": 2, "passed": False}
        self.assertEqual(
            summary(record, ["passed", "progress", "count"]), record
        )

    def test_empty_allowed_set(self):
        record = {}
        result = summary(record, [])
        self.assertIs(type(result), dict)
        self.assertEqual(result, {})
        self.assertIsNot(result, record)
        for extra in ({"count": 1}, {"passed": True}, {"log": MARKER}):
            with self.subTest(extra=extra):
                self.assert_rejected(summary, extra, [])

    def test_missing_items_are_rejected(self):
        self.assert_rejected(summary, {}, ["count"])
        for key in self.ALL:
            with self.subTest(key=key):
                record = {"count": 1, "progress": 2, "passed": True}
                del record[key]
                self.assert_rejected(summary, record, list(self.ALL))

    def test_extra_items_and_raw_logs_are_rejected(self):
        for key in ("log", "stdout", "stderr", "message", MARKER, 1, None):
            with self.subTest(key=key):
                record = {"count": 1, key: MARKER}
                self.assert_rejected(summary, record, ["count"])
        self.assert_rejected(summary, {"count": 1, "progress": 2}, ["count"])
        self.assert_rejected(summary, {"log": MARKER}, ["log"])

    def test_invalid_numbers(self):
        for key, maximum in (("count", 1000000), ("progress", 100)):
            values = (
                -1,
                maximum + 1,
                True,
                False,
                1.0,
                float("nan"),
                "1",
                MARKER,
                b"1",
                None,
                [1],
                {"value": 1},
            )
            for value in values:
                with self.subTest(key=key, value=value):
                    self.assert_rejected(summary, {key: value}, [key])

    def test_invalid_passed(self):
        for value in (0, 1, 1.0, "true", MARKER, None, [True]):
            with self.subTest(value=value):
                self.assert_rejected(summary, {"passed": value}, ["passed"])

    def test_record_must_be_dict(self):
        for value in (None, [], "count", b"{}", 1, [("count", 1)]):
            with self.subTest(value=value):
                self.assert_rejected(summary, value, ["count"])
        self.assert_rejected(summary, [], [])
        self.assert_rejected(summary, None, [])

    def test_invalid_allowed(self):
        for value in BAD_METRICS + ([MARKER],):
            with self.subTest(value=value):
                self.assert_rejected(summary, {"count": 1}, value)
        for value in (None, (), {}, ""):
            with self.subTest(empty=value):
                self.assert_rejected(summary, {}, value)

    def test_inputs_are_not_modified(self):
        cases = (
            ({"count": 1, "passed": True}, ["passed", "count"], True),
            ({"count": 1, "log": MARKER}, ["count"], False),
            ({"count": 1}, ["count", "count"], False),
            ({"count": -1}, ["count"], False),
        )
        for record, allowed, valid in cases:
            with self.subTest(allowed=allowed, valid=valid):
                record_before = copy.deepcopy(record)
                allowed_before = list(allowed)
                if valid:
                    summary(record, allowed)
                else:
                    self.assert_rejected(summary, record, allowed)
                self.assertEqual(record, record_before)
                self.assertEqual(list(record), list(record_before))
                self.assertEqual(allowed, allowed_before)


if __name__ == "__main__":
    unittest.main()
