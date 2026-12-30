"""End-to-end smoke tests of the two Git revisions in the local demo."""

from contextlib import chdir, closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "examples"), *sys.path]):
    from review_demo import git, run


class ReviewDemoTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "fixture"

    def test_rejected_and_corrected_revisions_have_distinct_evidence(self):
        result = run(self.root)
        self.assertEqual(result["verdicts"], ["reject", "pass"])
        self.assertTrue(result["pending_after_late_pass"])
        self.assertTrue(result["complete"] and result["matched"])
        self.assertFalse(result["merge_authorized"] or result["push_authorized"])
        with chdir(self.root / "A"):
            current = git("rev-parse", "HEAD")
            first = git("rev-parse", "HEAD^")
            self.assertEqual(git("diff", "--name-only", first, current), "src/aggregate/jobs.py")
            records = [json.loads(p.read_text(encoding="utf-8")) for p in Path("inbox").iterdir()]
        self.assertEqual({r["target"] for r in records}, {first, current})
        cases = {r["target"]: r["results"] for r in records}
        self.assertEqual([i["case"] for i in cases[first]], [i["case"] for i in cases[current]])
        self.assertEqual([i["case"] for i in cases[first] if not i["passed"]], ["all-success"])
        self.assertTrue(all(i["passed"] for i in cases[current]))

    def test_new_evidence_prevents_completion_after_reopen(self):
        result = run(self.root, change="evidence_ref")
        self.assertFalse(result["matched"] or result["complete"])
        path = self.root / "A/store/thinkrelay.sqlite3"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("SELECT state FROM reviews ORDER BY revision").fetchall(),
                             [("reject",), ("invalidated",)])
