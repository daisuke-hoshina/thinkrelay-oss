"""Observe the on-disk effects of the Hub change and the Git preview."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "examples"), *sys.path]):
    from progress_demo import run


class ProgressDemoTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve() / "demo"

    def scenario(self, pending):
        result = run(self.folder, pending=pending)
        root = self.folder / "A"
        self.assertEqual(result["request_id"], "demo-1")
        self.assertEqual([(t["seconds"], t["investigating"], t["escalated"])
                          for t in result["timeline"]],
                         [(59, False, False), (60, True, False),
                          (659, True, False), (660, True, True)])
        last = result["timeline"][-1]
        self.assertEqual(last["uncollected"], ["aggregate"])
        self.assertTrue(any(e["task_id"] == "aggregate" and e["decision_to"] == "thinking_partner"
                            for e in last["exceptions"]))
        self.assertIn("src/tests/checkout", result["protected"])
        self.assertEqual((root / "src/tests/checkout/scratch.log").read_text(), "keep this file\n")
        self.assertTrue((root / "src/aggregate/checkout/jobs.json").is_file())
        self.assertEqual(list((self.folder / "B/store").iterdir()), [])
        with closing(sqlite3.connect((root / "store/thinkrelay.sqlite3").as_uri() + "?mode=ro",
                                     uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            claims = db.execute("SELECT task_id,attempt FROM claims ORDER BY rowid").fetchall()
            self.assertEqual(claims, [(task, 1) for task in result["runs"]])
            messages = [json.loads(raw) for (raw,) in db.execute("SELECT body FROM outbox")]
        reports = [m for m in messages if m["kind"] == "report"]
        self.assertEqual(result["reports"], len(reports))
        return result, reports

    def test_unresolved_assignment_does_not_stop_independent_work(self):
        result, reports = self.scenario(True)
        self.assertEqual(result["runs"], ["tests"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["uncollected"], ["aggregate"])
        self.assertEqual(result["candidates"], [])
        self.assertEqual(reports, [])

    def test_ack_after_handover_and_single_report(self):
        result, reports = self.scenario(False)
        self.assertTrue(result["complete"])
        self.assertEqual(result["runs"], ["tests", "aggregate"])
        self.assertEqual(result["uncollected"], [])
        self.assertEqual(result["candidates"], ["src/aggregate/checkout"])
        report, = reports
        self.assertEqual((report["request_id"], report["sender"], report["recipient"]),
                         ("demo-1", "next", "p"))
        self.assertEqual(report["payload"]["uncollected"], [])
        self.assertEqual(report["payload"]["exceptions"], [])
        self.assertEqual({t["task_id"] for t in report["payload"]["tasks"]}, {"aggregate", "tests"})
