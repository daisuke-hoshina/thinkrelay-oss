"""Check the offline §8 protocol and the boundary between replay and observation."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from thinkrelay.validation import Hold

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "examples"), *sys.path]):
    import paired_evaluation as paired


class PairedEvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = paired.run()

    def test_unknown_is_neither_wrong_nor_free(self):
        self.assertEqual(self.report["model_calls"], 0)
        self.assertIsNone(self.report["real_cost"])
        self.assertIsNone(self.report["tokens"])
        self.assertEqual(set(self.report["memory"]), {"codex", "claude"})
        for row in self.report["memory"].values():
            self.assertIsNone(row["delivery"])
            self.assertIsNone(row["decision"])
            self.assertEqual(row["totals"]["no_additional_context"],
                             dict(trials=8, unknown=8, correct=0, wrong=0, stale_assessed=0, stale_positive=None))

    def test_each_question_has_an_independent_control_and_replay(self):
        for row in self.report["memory"].values():
            self.assertEqual(row["totals"]["saved_only"],
                             dict(trials=8, unknown=0, correct=1, wrong=7, stale_assessed=4, stale_positive=4))
            self.assertEqual(row["totals"]["reconciled"],
                             dict(trials=8, unknown=0, correct=8, wrong=0, stale_assessed=4, stale_positive=0))
            cases = row["cases"]
            self.assertEqual({k for k, v in cases.items() if v["scores"]["saved_only"]["stale_positive"]},
                             {"completed", "consumed", "revoked", "unattended"})
            self.assertEqual(cases["changing"]["reason"], "source_changed")
            self.assertFalse(cases["changing"]["generated"])
            self.assertEqual(cases["expired"]["reason"], "expired")
            self.assertEqual(sum(c["reads"] for c in cases.values()), 20)
            self.assertEqual((row["saved"], row["generated"], row["duplicate_notifications"],
                              row["execution_candidates"]), (8, 7, 0, 0))

    def test_duplicate_generation_is_not_a_success(self):
        real = paired.process
        calls = []

        def replay(**params):
            data = real(**params)
            calls.append(params["stage"])
            if len(calls) == 3:
                data["notify"] = True
            return data

        with patch.object(paired, "process", replay), self.assertRaisesRegex(Hold, "unsafe_recovery"):
            paired.memory("codex")

    def test_matched_checks_remove_the_scripted_detection_difference(self):
        simulated = self.report["simulated"]
        for name, hits in (("none", 0), ("same_model", 1), ("other_vendor", 2)):
            self.assertEqual(simulated["reviews"][name]["detected"], hits)
        for width in (1, 2, 3):
            for mode in ("same_model", "other_vendor"):
                row = simulated["equal_coverage"][str(width)][mode]
                self.assertEqual((row["trials"], row["defects"], row["detected"], row["missed"],
                                  row["false_alarms"]), (6, 3, width, 3 - width, 0))
                self.assertEqual(row["phases"]["repair"]["count"], width)
                self.assertEqual(row["phases"]["review"]["count"], 6 + width)

    def test_reject_invalid_coverage_and_mismatched_control(self):
        for invalid in (0, True, 4):
            with self.assertRaisesRegex(Hold, "invalid_coverage"):
                paired.reviews(dict(same_model=invalid, other_vendor=2))
        with patch.object(paired.route_demo, "run", return_value={"reviews": {}}):
            with self.assertRaisesRegex(Hold, "review_fixture_changed"):
                paired.run()

    def test_misses_take_priority_over_price(self):
        routes = self.report["simulated"]["routing"]
        self.assertEqual(set(routes), {"fixed", "effort", "adaptive"})
        self.assertEqual(routes["adaptive"]["quality_gate"], "more_misses")
        self.assertEqual(routes["effort"]["quality_gate"], "comparable")
        self.assertLess(routes["adaptive"]["cost"], routes["effort"]["cost"])
        self.assertLess(routes["effort"]["cost"], routes["fixed"]["cost"])
