"""M06 の並行評価。実案件や台帳を使わず公開 API の入出力を照合する。"""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
from itertools import product
import json
import unittest

from thinkrelay.shadow import evaluate
from thinkrelay.validation import Hold


def task(**changes):
    return dict(state="verified", artifact=True, evidence=True, bound=True,
                observation="matched", required=False) | changes


def frame(sequence=1, *, complete=True, uncollected=0, **changes):
    return dict(sequence=sequence, tasks=[task()], withdrawn=False, conflict=False, review="pass",
                reference=dict(complete=complete, uncollected=uncollected)) | changes


def trace(*frames):
    return dict(schema_version=1, frames=list(frames))


class ShadowCase(unittest.TestCase):
    def call(self, data, **options):
        # repr なら入力の真偽値が 0/1 に書き換わる場合も検出できる。
        before = repr(data)
        output = StringIO()
        try:
            with redirect_stdout(output), redirect_stderr(output):
                return evaluate(data, **options)
        finally:
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(repr(data), before)

    def compare(self, *frames, differences=0, optimistic=0, **options):
        report = self.call(trace(*frames), **options)
        self.assertIs(type(report), dict)
        self.assertEqual(json.loads(json.dumps(report, allow_nan=False)), report)
        self.assertEqual(set(report), {"schema_version", "strict", "compared", "differences",
                                       "optimistic", "frames"})
        self.assertIs(report["strict"], options.get("strict", False))
        for name, value in dict(schema_version=1, compared=len(frames), differences=differences,
                                optimistic=optimistic).items():
            self.assertIs(type(report[name]), int)
            self.assertEqual(report[name], value, name)
        rows = report["frames"]
        self.assertIs(type(rows), list)
        self.assertEqual(len(rows), len(frames))
        for i, row in enumerate(rows, 1):
            self.assertIs(type(row), dict)
            self.assertEqual(set(row), {"sequence", "complete", "uncollected", "unobserved",
                                        "reasons", "differences", "optimistic"})
            self.assertEqual(row["sequence"], i)
            for key in ("sequence", "uncollected", "unobserved"):
                self.assertIs(type(row[key]), int)
            for key in ("complete", "optimistic"):
                self.assertIs(type(row[key]), bool)
            for key in ("reasons", "differences"):
                self.assertIs(type(row[key]), list)
                self.assertTrue(all(type(v) is str for v in row[key]))
                self.assertEqual(len(row[key]), len(set(row[key])))
        return rows

    def check(self, row, complete, *, reasons=(), uncollected=0, unobserved=0,
              differences=(), optimistic=False):
        self.assertIs(row["complete"], complete)
        self.assertEqual(row["uncollected"], uncollected)
        self.assertEqual(row["unobserved"], unobserved)
        self.assertCountEqual(row["reasons"], reasons)
        self.assertCountEqual(row["differences"], differences)
        self.assertIs(row["optimistic"], optimistic)


class CompletionTests(ShadowCase):
    def test_verified_with_all_proofs(self):
        data = frame(tasks=[task(), task(required=True)])
        self.check(self.compare(data)[0], True)
        self.check(self.compare(data, strict=True)[0], True)

    def test_state_is_independent_of_proof_flags(self):
        for state in ("created", "assigned", "starting", "running", "unknown", "reported",
                      "failed", "held", "cancelled"):
            with self.subTest(state=state):
                row, = self.compare(frame(tasks=[task(), task(state=state)], complete=False))
                reasons = ["not_verified"]
                if state == "unknown":
                    reasons.append("execution_unknown")
                self.check(row, False, reasons=reasons)

    def test_each_proof_is_necessary_only_artifacts_affect_uncollected(self):
        for name, reason, missing in (("artifact", "missing_artifact", 1),
                                      ("evidence", "missing_evidence", 0),
                                      ("bound", "review_unbound", 0)):
            with self.subTest(field=name):
                data = frame(tasks=[task(**{name: False}), task()], complete=False, uncollected=missing)
                self.check(self.compare(data)[0], False, reasons=[reason], uncollected=missing)

    def test_review_is_required_even_with_task_proofs(self):
        for review, reason in (("none", "review_missing"), ("pending", "review_pending"),
                               ("reject", "review_reject"), ("invalidated", "review_invalidated")):
            with self.subTest(review=review):
                row, = self.compare(frame(complete=False, review=review))
                self.check(row, False, reasons=[reason])

    def test_observations_optional_required_and_strict(self):
        for strict, required in product((False, True), repeat=2):
            for observation, reason in (
                ("matched", None),
                ("unknown", "observation_unconfirmed" if required or strict else None),
                ("unverified", "observation_unconfirmed"),
                ("mismatch", "observation_mismatch"),
            ):
                with self.subTest(strict=strict, required=required, observation=observation):
                    data = frame(tasks=[task(required=True), task(required=required, observation=observation)],
                                 complete=reason is None)
                    row, = self.compare(data, strict=strict)
                    self.check(row, reason is None, reasons=[reason] if reason else [],
                               unobserved=int(observation != "matched"))

    def test_default_strict_counterfactual_does_not_change_later_default(self):
        data = frame(tasks=[task(observation="unknown")])
        default, = self.compare(data)
        self.check(default, True, unobserved=1)
        strict, = self.compare(data, strict=True, differences=1)
        self.check(strict, False, reasons=["observation_unconfirmed"], unobserved=1,
                   differences=["complete"])
        self.assertEqual(self.compare(data, strict=False), [default])
        self.assertEqual(self.compare(data), [default])

    def test_concurrent_blockers_all_explained_once(self):
        tasks = [task(state="unknown", artifact=False, observation="mismatch"),
                 task(state="reported", evidence=False, observation="unverified"),
                 task(bound=False, artifact=False, required=True, observation="unknown"),
                 task(state="unknown", evidence=False, observation="mismatch")]
        data = frame(tasks=tasks, review="invalidated", withdrawn=True, conflict=True)
        expected = ["withdrawn", "conflict", "review_invalidated", "not_verified",
                    "execution_unknown", "missing_artifact", "missing_evidence", "review_unbound",
                    "observation_mismatch", "observation_unconfirmed"]
        row, = self.compare(data, differences=1)
        self.check(row, False, reasons=expected, uncollected=2, unobserved=4,
                   differences=["complete", "uncollected"])
        self.assertEqual(self.compare(deepcopy(data), differences=1), [row])

    def test_invalidation_conflict_and_recovery(self):
        rows = self.compare(frame(), frame(2, review="invalidated", complete=False),
                            frame(3, conflict=True, complete=False), frame(4),
                            frame(5, withdrawn=True, complete=False),
                            frame(6, withdrawn=True, complete=False))
        self.check(rows[0], True)
        self.check(rows[1], False, reasons=["review_invalidated"])
        self.check(rows[2], False, reasons=["conflict"])
        self.check(rows[3], True)
        for row in rows[4:]:
            self.check(row, False, reasons=["withdrawn"])

    def test_correction_and_loss_of_previously_collected_artifact(self):
        rows = self.compare(frame(1, tasks=[task(state="unknown"), task()], complete=False),
                            frame(2, tasks=[task(), task()]),
                            frame(3, tasks=[task(), task(artifact=False)], complete=False, uncollected=1),
                            frame(4, tasks=[task(state="running"), task()], complete=False))
        self.check(rows[0], False, reasons=["execution_unknown", "not_verified"])
        self.check(rows[1], True)
        self.check(rows[2], False, reasons=["missing_artifact"], uncollected=1)
        self.check(rows[3], False, reasons=["not_verified"])


class ComparisonTests(ShadowCase):
    def test_reference_changes_differences_but_cannot_supply_proof(self):
        # 同じ事実に異なる参照値を順に与える。2 項目が違っても差異は 1 フレーム。
        facts = [task(artifact=False), task(evidence=False)]
        rows = self.compare(frame(1, tasks=facts, complete=False, uncollected=1),
                            frame(2, tasks=facts, complete=True, uncollected=1),
                            frame(3, tasks=facts, complete=False, uncollected=2),
                            frame(4, tasks=facts, complete=True, uncollected=0), differences=3)
        for row, different in zip(rows, [[], ["complete"], ["uncollected"], ["complete", "uncollected"]]):
            self.check(row, False, reasons=["missing_artifact", "missing_evidence"],
                       uncollected=1, differences=different)

    def test_withheld_completion_is_flagged_even_if_collection_matches(self):
        rows = self.compare(frame(), frame(2, complete=False), frame(3, complete=False, uncollected=1),
                            frame(4, complete=True, uncollected=1), differences=3, optimistic=2)
        self.check(rows[0], True)
        self.check(rows[1], True, differences=["complete"], optimistic=True)
        self.check(rows[2], True, differences=["complete", "uncollected"], optimistic=True)
        self.check(rows[3], True, differences=["uncollected"])

    def test_strict_changes_optimism_without_changing_observation_count(self):
        data = frame(complete=False, tasks=[task(observation="unknown"), task()])
        row, = self.compare(data, differences=1, optimistic=1)
        self.check(row, True, unobserved=1, differences=["complete"], optimistic=True)
        strict, = self.compare(data, strict=True)
        self.check(strict, False, unobserved=1, reasons=["observation_unconfirmed"])

    def test_maximum_frame_and_task_counts_include_the_last_position(self):
        frames = [frame(i, tasks=[task() for _ in range(64)]) for i in range(1, 257)]
        frames[0]["tasks"] = [task(artifact=False) for _ in range(64)]
        frames[0]["reference"] = dict(complete=False, uncollected=64)
        frames[-1]["tasks"][-1] = task(artifact=False, observation="unknown")
        rows = self.compare(*frames, differences=1)
        self.check(rows[0], False, reasons=["missing_artifact"], uncollected=64)
        for row in rows[1:-1]:
            self.check(row, True)
        self.check(rows[-1], False, reasons=["missing_artifact"], uncollected=1, unobserved=1,
                   differences=["complete", "uncollected"])


class ValidationTests(ShadowCase):
    private = "synthetic-private-401"

    def hold(self, data, **options):
        with self.assertRaises(Hold) as caught:
            self.call(data, **options)
        error = caught.exception
        self.assertGreaterEqual(len(error.args), 2)
        self.assertTrue(all(type(arg) is str and arg for arg in error.args))
        self.assertNotIn(self.private, repr((error, vars(error))))
        return error.args

    def test_all_fields_mandatory_and_no_extra_fields_at_any_depth(self):
        valid = trace(frame())
        for path in ((), ("frames", 0), ("frames", 0, "reference"), ("frames", 0, "tasks", 0)):
            def node(data):
                for key in path:
                    data = data[key]
                return data

            for key in node(valid):
                with self.subTest(path=path, missing=key):
                    data = deepcopy(valid)
                    del node(data)[key]
                    self.hold(data)
            for key in (self.private, "run_id", "path", 1, None):
                with self.subTest(path=path, extra=key):
                    data = deepcopy(valid)
                    node(data)[key] = self.private
                    self.hold(data)

    def test_closed_input_containers(self):
        for wrong in (None, 1, False, self.private, [], ()):
            with self.subTest(value=wrong):
                self.hold(wrong)
                self.hold(trace(wrong))
                self.hold(trace(frame(reference=wrong)))
                self.hold(trace(frame(tasks=[wrong])))
        for wrong in (None, True, self.private, {}, (frame(),)):
            self.hold(dict(schema_version=1, frames=wrong))
        for wrong in (None, True, self.private, {}, (task(),)):
            self.hold(trace(frame(tasks=wrong)))

    def test_strict_and_all_boolean_fields_reject_truthy_or_falsy_substitutes(self):
        for wrong in (None, 0, 1, 0.0, 1.0, "true", "false", [], {}, self.private):
            with self.subTest(value=wrong):
                self.hold(trace(frame()), strict=wrong)
                for name in ("withdrawn", "conflict", "complete"):
                    self.hold(trace(frame(**{name: wrong})))
                for name in ("artifact", "evidence", "bound", "required"):
                    self.hold(trace(frame(tasks=[task(**{name: wrong})])))

    def test_schema_sequence_and_reference_count_are_strict_integers(self):
        for wrong in (True, False, 1.0, 0.0, "1", None, [], {}, self.private):
            with self.subTest(value=wrong):
                self.hold(dict(trace(frame()), schema_version=wrong))
                self.hold(trace(frame(wrong)))
                self.hold(trace(frame(uncollected=wrong)))

    def test_unknown_versions_and_reference_count_out_of_range(self):
        for version in (-1, 0, 2):
            self.hold(dict(trace(frame()), schema_version=version))
        for number in (-1, 2, 64):
            self.hold(trace(frame(uncollected=number)))

    def test_closed_state_review_observation_vocabularies(self):
        for wrong in (None, 0, True, [], {}, "", "VERIFIED", "pass ", self.private):
            with self.subTest(value=wrong):
                self.hold(trace(frame(review=wrong)))
                self.hold(trace(frame(tasks=[task(state=wrong)])))
                self.hold(trace(frame(tasks=[task(observation=wrong)])))
        self.hold(trace(frame(review="verified")))
        self.hold(trace(frame(tasks=[task(state="matched")])))
        self.hold(trace(frame(tasks=[task(observation="pass")])))

    def test_trace_and_task_lengths_must_be_bounded_and_nonempty(self):
        self.hold(trace())
        self.hold(trace(*(frame(i) for i in range(1, 258))))
        self.hold(trace(frame(tasks=[])))
        self.hold(trace(frame(tasks=[task() for _ in range(65)])))

    def test_task_count_cannot_change_in_either_direction(self):
        one, two = [task()], [task(), task()]
        for first, second in ((one, two), (two, one)):
            self.hold(trace(frame(tasks=first), frame(2, tasks=second)))

    def test_sequence_must_start_at_one_and_never_skip_repeat_or_reorder(self):
        for ids in ((0,), (2,), (1, 1), (1, 3), (1, 3, 2), (1, 2, 1)):
            with self.subTest(ids=ids):
                self.hold(trace(*(frame(i) for i in ids)))

    def test_withdrawal_is_irreversible_even_after_an_intermediate_frame(self):
        self.hold(trace(frame(), frame(2, withdrawn=True), frame(3, withdrawn=True), frame(4)))

    def test_malformed_last_task_rejects_all_frames_without_partial_report(self):
        data = trace(frame(tasks=[task(), task()]), frame(2, complete=False, tasks=[task(), task()]))
        data["frames"][-1]["tasks"][-1]["state"] = self.private
        self.hold(data, strict=True)

    def test_hold_reasons_and_references_do_not_depend_on_private_text(self):
        first, second = self.private, self.private + "-other"
        self.assertEqual(self.hold(trace(frame(review=first))),
                         self.hold(trace(frame(review=second))))
        self.assertEqual(self.hold(trace(frame(**{first: True}))),
                         self.hold(trace(frame(**{second: True}))))
