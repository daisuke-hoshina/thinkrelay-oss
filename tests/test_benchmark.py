"""End-to-end and paired evaluation checks for M05."""

import io
import json
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from thinkrelay.benchmark import compare, history_entry
from thinkrelay.cli import main
from thinkrelay.validation import Hold


def cli(*argv):
    output = io.StringIO()
    with redirect_stdout(output):
        code = main(argv)
    return code, json.loads(output.getvalue())


def trial(key="a", cost=10):
    return dict(case=key, defect=False, flagged=False, steps=[
        dict(phase="initial", cost=cost, elapsed_ms=30),
        dict(phase="review", cost=0, elapsed_ms=5),
    ])


class Metrics(unittest.TestCase):
    def test_incomplete_totals(self):
        row = trial(cost=None)
        score = compare(dict(fixed=[trial()], adaptive=[row]), baseline="fixed")["adaptive"]
        self.assertEqual(score["quality_gate"], "incomplete")
        self.assertIsNone(score["cost"])
        self.assertEqual(score["elapsed_ms"], 35)
        self.assertIsNone(score["detection_rate"])
        self.assertIsNone(score["miss_rate"])
        self.assertEqual(score["phases"]["review"]["cost"], 0)
        row["steps"][0].update(cost=0, elapsed_ms=None)
        stats = compare(dict(fixed=[row], effort=[trial()]), baseline="fixed")
        self.assertIsNone(stats["fixed"]["elapsed_ms"])
        self.assertEqual(stats["effort"]["quality_gate"], "incomplete")

    def test_quality_before_savings(self):
        rows = [trial("a"), dict(trial("b"), defect=True, flagged=True)]
        other = [dict(trial("b", 1), defect=True), trial("a", 1)]
        score = compare(dict(fixed=rows, cheaper=other), baseline="fixed")["cheaper"]
        self.assertEqual(score["cost"], 2)
        self.assertEqual(score["quality_gate"], "more_misses")
        self.assertEqual(score["miss_rate"], 1)
        other[1]["flagged"] = other[0]["flagged"] = True
        score = compare(dict(fixed=rows, cheaper=other), baseline="fixed")["cheaper"]
        self.assertEqual(score["false_positive_rate"], 1)
        self.assertEqual(score["quality_gate"], "quality_regression")

    def test_unpaired_or_invalid(self):
        for rows in ([], [trial("b")], [trial(), trial()], [trial(cost=True)], [trial(cost=-1)],
                     [dict(trial(), steps=[])], [dict(trial(), defect=None)], [trial(cost=0.5)]):
            with self.subTest(rows=rows), self.assertRaises(Hold):
                compare(dict(fixed=[trial()], other=rows), baseline="fixed")
        for phase in ("retry", "repair", "other", []):
            bad = trial()
            bad["steps"][0]["phase"] = phase
            with self.assertRaises(Hold):
                compare(dict(fixed=[trial()], other=[bad]), baseline="fixed")

    def test_unknown_observation_never_imputed(self):
        t = dict(role="spoke", kind="log", risk=1, difficulty=1)
        p = dict(vendor="West", model="small", effort="low")
        args = dict(passed=True, missed=False, run_id="r", cost=None, elapsed_ms=12)
        for status in ["unknown", "mismatch", "unverified", None]:
            raw = dict(selected=p, observed=p, observation_status=status)
            self.assertIsNone(history_entry(t, raw, **args)["profile"])
        record = dict(selected=p, observed=dict(p, vendor="Other"), observation_status="matched")
        with self.assertRaises(Hold):
            history_entry(t, record, **args)
        record["observed"] = p.copy()
        outcome = history_entry(t, record, **args)
        self.assertEqual(outcome["profile"], p)
        self.assertIsNone(outcome["cost"])


class RoutingCommands(unittest.TestCase):
    def test_demo(self):
        code, result = cli("routing-demo")
        self.assertEqual(code, 0)
        self.assertTrue(result["synthetic"])
        choices = result["choices"]
        self.assertEqual(choices["adaptive"]["filter"]["vendor"], "West")
        self.assertEqual(result["after_miss"], choices["effort"]["filter"])
        self.assertEqual(choices["adaptive"]["implement"], choices["effort"]["implement"])
        self.assertEqual(choices["adaptive"]["safety"], choices["fixed"]["safety"])
        self.assertEqual([result["reviews"][k]["missed"]
                          for k in ("none", "same_model", "other_vendor")], [3, 2, 1])
        for mode, cost, ms, first, misses in (("fixed", 94, 975, 4, 0), ("effort", 70, 735, 4, 0),
                                               ("adaptive", 64, 679, 3, 1)):
            row = result["comparison"][mode]
            self.assertEqual((row["cost"], row["elapsed_ms"], row["first_pass"], row["missed"]),
                             (cost, ms, first, misses))
            self.assertEqual(row["trials"], 6)
            self.assertEqual(row["quality_gate"], "more_misses" if misses else "comparable")
            for name, count in dict(retry=1, review=7, repair=1, initial=6).items():
                self.assertEqual(row["phases"][name]["count"], count)
        ledger = result["ledger"]
        self.assertEqual((ledger["samples_before"], ledger["samples_after"]), (2, 3))
        self.assertEqual(ledger["verification"], "matched")
        self.assertEqual(ledger["review"], "matched")
        self.assertNotEqual(ledger["reviewer"]["vendor"], ledger["implementation"]["vendor"])

    def test_example_and_invalid_manifest(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "routing.json"
        code, result = cli("route", "--config", str(example))
        self.assertEqual(code, 0)
        self.assertEqual(result["policy_ref"], "example-v1")
        self.assertEqual(result["candidates"][1]["excluded"], "severe_miss")
        self.assertEqual(result["selected"], result["requested"])
        self.assertEqual(result["rule"]["alternatives"], [])
        data = json.loads(example.read_bytes())
        with TemporaryDirectory() as tmp:
            path = Path(tmp, "config.json")
            args = ["route", "--config", str(path)]
            for bad in (None, {}, dict(data, schema_version=True), dict(data, policy_ref=""),
                        dict(data, unknown=1), dict(data, mode="automatic")):
                path.write_text(json.dumps(bad))
                self.assertEqual(cli(*args)[0], 2)
            path.write_text('{"version":1,"version":2}')
            self.assertEqual(cli(*args)[1]["reason"], "invalid_json")
            changed = deepcopy(data)
            changed["capabilities"][0]["additional_cost"] = None
            path.write_text(json.dumps(changed))
            self.assertEqual(cli(*args)[0], 2)
            self.assertEqual(cli(*args, "--config", str(path))[0], 2)
            self.assertEqual(cli("routing-demo", "--extra")[0], 2)
