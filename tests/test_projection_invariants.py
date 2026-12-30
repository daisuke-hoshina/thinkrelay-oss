"""同じ事実からの再計算、複数時点の比較、入力と結果の独立性。"""

from copy import deepcopy
from itertools import product
import unittest

from thinkrelay.shadow import evaluate
from thinkrelay.validation import Hold


def frame(sequence, **changes):
    task = dict(state="verified", artifact=True, evidence=True, bound=True,
                observation="matched", required=False)
    return dict(sequence=sequence, tasks=[task], withdrawn=False, conflict=False,
                review="pass", reference=dict(complete=True, uncollected=0)) | changes


class ProjectionInvariants(unittest.TestCase):
    def test_reference_cannot_change_prediction_or_reasons(self):
        task = frame(1)["tasks"][0]
        tasks = [task, dict(task, observation="unknown")]
        references = [dict(complete=c, uncollected=u) for c, u in product((False, True), range(3))]
        trace = dict(schema_version=1, frames=[frame(i, tasks=tasks, reference=ref)
                                               for i, ref in enumerate(references, 1)])
        original = deepcopy(trace)
        for strict in (False, True):
            result = evaluate(trace, strict=strict)
            self.assertEqual(result["differences"], 5)
            self.assertEqual(result["optimistic"], 0 if strict else 3)
            for item in result["frames"]:
                self.assertIs(item["complete"], not strict)
                self.assertEqual((item["uncollected"], item["unobserved"]), (0, 1))
                self.assertEqual(item["reasons"], ["observation_unconfirmed"] if strict else [])
            result["frames"][0]["reasons"].append("changed")
            self.assertNotIn("changed", result["frames"][1]["reasons"])
        self.assertEqual(trace, original)

    def test_recovery_and_invalidation_are_local_but_withdrawal_is_final(self):
        frames = [frame(1, review="pending"), frame(2), frame(3, review="invalidated"),
                  frame(4), frame(5, withdrawn=True), frame(6, withdrawn=True)]
        trace = dict(schema_version=1, frames=frames)
        self.assertEqual([f["reasons"] for f in evaluate(trace)["frames"]],
                         [["review_pending"], [], ["review_invalidated"], [], ["withdrawn"], ["withdrawn"]])
        frames[-1]["withdrawn"] = False
        with self.assertRaises(Hold):
            evaluate(trace)

    def test_shared_tasks_do_not_collapse_counts_or_duplicate_reasons(self):
        task = dict(state="unknown", artifact=False, evidence=False, bound=False,
                    observation="unverified", required=False)
        tasks = [task, dict(task, observation="mismatch")] * 32
        frames = [frame(i, tasks=tasks, review="reject", withdrawn=True, conflict=True)
                  for i in range(1, 257)]
        output = evaluate(dict(schema_version=1, frames=frames))
        self.assertEqual((output["compared"], output["differences"], output["optimistic"]), (256, 256, 0))
        for item in output["frames"]:
            self.assertEqual((item["uncollected"], item["unobserved"]), (64, 64))
            self.assertEqual(item["reasons"], [
                "withdrawn", "conflict", "review_reject", "not_verified", "execution_unknown",
                "missing_artifact", "missing_evidence", "review_unbound",
                "observation_mismatch", "observation_unconfirmed",
            ])

    def test_reject_unexpected_python_types_without_converting_them(self):
        class StringTrap(str):
            def __str__(self):
                raise AssertionError("value converted")

            def __eq__(self, other):
                raise AssertionError("value compared")

        trace = dict(schema_version=1, frames=[frame(1), frame(2, review=StringTrap("private"))])
        with self.assertRaises(Hold) as caught:
            evaluate(trace)
        self.assertNotIn("private", str(caught.exception))
