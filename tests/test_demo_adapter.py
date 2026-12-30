"""M02-09 の担当ごとの実行、交換、固定版の検査。合成データのみを使う。"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from thinkrelay.demo_adapter import decide, inspect_revision, perform
from thinkrelay.validation import Hold


BASE, FIRST, FIXED = "a" * 40, "b" * 40, "c" * 40


def added(name, content):
    """二つの新規ファイルから、Git の通常の unified diff 形式で合成差分を作る。"""
    data = content.encode()
    digest = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
    lines = content.splitlines(keepends=True)
    return (f"diff --git a/{name} b/{name}\nnew file mode 100644\n"
            f"index 0000000..{digest[:7]}\n--- /dev/null\n+++ b/{name}\n"
            f"@@ -0,0 +1,{len(lines)} @@\n" + "".join("+" + line for line in lines))


def example_answer(stage, payload):
    """仕様から手で作った判断。担当同士で実装や採点結果を参照しない。"""
    if stage == "aggregate":
        return dict(select="failed", field="job_id", order="input", invalid="reject")
    if stage == "tests":
        expected = {item["case"]: None for item in payload["inputs"]}
        expected.update({"mixed": ["C", "B"], "all-success": [], "empty": [], "unicode": ["雪", " 雪 "]})
        return dict(expectations=expected)
    if stage == "fix":
        return {"no_failures": "empty"}
    snapshot = payload["snapshot"]
    sample = next(test for test in payload["results"] if test["case"] == "all-success")
    failed = [] if json.loads(sample["output"]) == [] else ["all-success"]
    return dict(target_sha=snapshot["target_sha"], evidence_ref=snapshot["evidence_ref"],
                failed=failed, verdict="reject" if failed else "pass")


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.a = self.root / "A"
        self.b = self.root / "B"
        self.a.mkdir()
        self.b.mkdir()
        self.jobs, self.cases = self.a / "jobs.py", self.b / "cases.json"

    def build(self, exchange=None):
        return perform("aggregate", self.a, exchange=exchange), perform("tests", self.b, exchange=exchange)

    def inputs(self, target=FIRST):
        code, conditions = self.jobs.read_text(), self.cases.read_text()
        return dict(code=code, conditions=conditions, base_sha=BASE, target_sha=target,
                    diff=added("cases.json", conditions) + added("jobs.py", code), spec_ref="spec-1")

    def test_synthetic_round_trip(self):
        workers = self.build()
        reviewed = []
        for stage, target, verdict in (("review1", FIRST, "reject"), ("review2", FIXED, "pass")):
            if target == FIXED:
                reviewed.append(perform("fix", self.a))
            snapshot, evidence = inspect_revision(**self.inputs(target))
            proof = json.dumps(evidence, sort_keys=True).encode()
            self.assertEqual(snapshot["evidence_ref"], hashlib.sha256(proof).hexdigest())
            self.assertEqual(snapshot["conditions_ref"], hashlib.sha256(self.cases.read_bytes()).hexdigest())
            self.assertEqual(evidence["failed_job_ids"], ["C", "B"])
            self.assertEqual(evidence["failed"], ["all-success"] if target == FIRST else [])
            actual = {row["case"]: row for row in evidence["results"]}
            self.assertEqual(actual["all-success"]["output"], '["A"]' if target == FIRST else "[]")
            self.assertEqual(actual["empty"]["output"], "[]")
            self.assertEqual(json.loads(actual["unicode"]["output"]), ["雪", " 雪 "])
            for invalid in ("duplicate", "missing", "unknown", "partial", "non-object", "non-array",
                            "extra", "blank", "invalid-id", "empty-id", "malformed", "duplicate-key",
                            "invalid-utf8", "missing-id"):
                row = actual[invalid]
                self.assertEqual((row["code"], row["output"], row["stderr"]), (2, "", "invalid jobs\n"))
            review = decide(stage, snapshot, evidence)
            self.assertEqual(review["verdict"], verdict)
            self.assertEqual(review["evidence_ref"], snapshot["evidence_ref"])
            self.assertEqual([f["reproduction_ref"] for f in review["findings"]], evidence["failed"])
            reviewed.append(review)
        pids = [r["pid"] for r in (*workers, *reviewed)]
        self.assertEqual(len(set(pids)), 5)
        self.assertNotIn(os.getpid(), pids)

    def test_exchange_answers_all_stages(self):
        observed = {}

        def respond(stage, payload):
            observed[stage] = payload
            return example_answer(stage, payload)

        self.build(respond)
        first = inspect_revision(**self.inputs())
        self.assertEqual(decide("review1", *first, exchange=respond)["verdict"], "reject")
        perform("fix", self.a, exchange=respond)
        second = inspect_revision(**self.inputs(FIXED))
        self.assertEqual(decide("review2", *second, exchange=respond)["verdict"], "pass")
        self.assertEqual(list(observed), ["aggregate", "tests", "review1", "fix", "review2"])
        for stage, payload in observed.items():
            self.assertEqual(payload["stage"], stage)
            self.assertIsInstance(payload["expected"], dict)
            self.assertIn("UTF-8", payload["spec"])
            self.assertNotEqual(payload["expected"], example_answer(stage, payload))
        self.assertEqual(observed["fix"]["reproduction"]["output"], '["A"]')
        self.assertFalse(any("expected" in case for case in observed["tests"]["inputs"]))
        saved = {row["case"]: row["expected"] for row in json.loads(self.cases.read_text())}
        self.assertEqual(saved, example_answer("tests", observed["tests"])["expectations"])
        for stage in ("review1", "review2"):
            self.assertEqual(observed[stage].keys(), {"stage", "spec", "expected", "snapshot", "diff", "results"})
            for row in observed[stage]["results"]:
                self.assertFalse({"passed", "expected", "verdict"} & row.keys())

    def test_workers_overlap_and_outputs_are_separate(self):
        ready = Barrier(2, timeout=5)
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(perform, "aggregate", self.a, ready=ready.wait)
            b = pool.submit(perform, "tests", self.b, ready=ready.wait)
            first, second = a.result(), b.result()
        self.assertNotEqual(first["pid"], second["pid"])
        self.assertLess(max(first["started_ns"], second["started_ns"]),
                        min(first["finished_ns"], second["finished_ns"]))
        self.assertEqual(list(self.a.iterdir()), [self.jobs])
        self.assertEqual(list(self.b.iterdir()), [self.cases])

    def test_unsupported_stage_or_wrong_answer_never_writes(self):
        for role in ("fix", "review1", "../bad"):
            with self.subTest(role=role), self.assertRaises(Hold):
                perform(role, self.a)
        for reply in (None, {}, "bad", dict(code="raise SystemExit(9)"),
                      dict(select="success", field="job_id", order="input", invalid="reject")):
            with self.subTest(reply=reply), self.assertRaises(Hold):
                perform("aggregate", self.a, exchange=lambda *args: reply)
            self.assertEqual(list(self.a.iterdir()), [])

    def test_invalid_test_response_cannot_change_the_contract(self):
        for key, value in (("mixed", ["B", "C"]), ("all-success", ["A"]),
                           ("missing", []), ("extra-case", None)):
            def exchange(stage, payload):
                reply = example_answer(stage, payload)
                reply["expectations"][key] = value
                return reply

            with self.subTest(key=key), self.assertRaises(Hold):
                perform("tests", self.b, exchange=exchange)
            self.assertFalse(self.cases.exists())

    def test_no_implicit_fallback_after_callback_error(self):
        called = []

        def exchange(stage, payload):
            called.append(stage)
            raise RuntimeError("private information")

        with self.assertRaises(Hold) as error:
            perform("aggregate", self.a, exchange=exchange)
        self.assertNotIn("private", str(error.exception))
        self.assertEqual(called, ["aggregate"])
        self.assertFalse(self.jobs.exists())

    def test_expiry_does_not_apply_late_response(self):
        resume, done = Event(), Event()

        def blocked(stage, payload):
            resume.wait(5)
            done.set()
            return example_answer(stage, payload)

        try:
            with patch("thinkrelay.demo_adapter._EXCHANGE_SECONDS", 0.02), self.assertRaises(Hold) as error:
                perform("aggregate", self.a, exchange=blocked)
            self.assertEqual(error.exception.args[0], "demo_exchange_timeout")
        finally:
            resume.set()
        self.assertTrue(done.wait(2))
        self.assertFalse(self.jobs.exists())

    def test_repeated_output_and_wrong_fix_preserve_existing_file(self):
        perform("aggregate", self.a)
        before = self.jobs.read_bytes()
        with self.assertRaises(Hold):
            perform("aggregate", self.a)
        with self.assertRaises(Hold):
            perform("fix", self.a, exchange=lambda *args: {"no_failures": "first"})
        self.assertEqual(self.jobs.read_bytes(), before)
        self.jobs.write_text("raise SystemExit('not a fixture')")
        with self.assertRaises(Hold):
            perform("fix", self.a)
        self.assertEqual(self.jobs.read_text(), "raise SystemExit('not a fixture')")

    def test_fix_does_not_follow_replaced_link(self):
        perform("aggregate", self.a)
        before = self.jobs.read_bytes()
        original = self.root / "preserved.py"

        def swap(stage, payload):
            self.jobs.rename(original)
            self.jobs.symlink_to(original)
            return example_answer(stage, payload)

        with self.assertRaises(Hold):
            perform("fix", self.a, exchange=swap)
        self.assertEqual(original.read_bytes(), before)

    def test_rejects_modified_commit_or_diff(self):
        self.build()
        initial = self.inputs()
        marker = self.root / "unexpected-file"
        malicious = f'open({str(marker)!r}, "w").close()\n'
        for field, replacement in (("code", malicious), ("conditions", "[]"),
                                   ("diff", initial["diff"] + "+other\n"),
                                   ("diff", initial["diff"].replace("jobs.py", "renamed.py")),
                                   ("diff", initial["diff"].replace("100644", "100755")),
                                   ("diff", initial["diff"].replace("import sys", "import os")),
                                   ("base_sha", FIRST), ("target_sha", "unknown"), ("spec_ref", "")):
            with self.subTest(field=field), self.assertRaises(Hold):
                inspect_revision(**dict(initial, **{field: replacement}))
        self.assertFalse(marker.exists())

    def test_untrusted_working_modules_are_not_imported(self):
        (self.a / "json.py").write_text("raise RuntimeError('unexpected import')\n")
        with patch.dict(os.environ, {"PYTHONPATH": str(self.a)}):
            perform("aggregate", self.a)
        self.assertTrue(self.jobs.is_file())
        self.assertFalse((self.a / "__pycache__").exists())

    def test_evidence_must_match_the_fixed_snapshot(self):
        self.build()
        snapshot, proof = inspect_revision(**self.inputs())
        changed = deepcopy(proof)
        changed["results"][1]["passed"] = 1
        changed["failed"] = []
        forged = hashlib.sha256(json.dumps(changed, sort_keys=True).encode()).hexdigest()
        pairs = [(dict(snapshot, evidence_ref=forged), changed),
                 (dict(snapshot, target_sha=FIXED), proof),
                 (dict(snapshot, conditions_ref="other"), proof),
                 (dict(snapshot, spec_ref="other"), proof)]
        for changed_snapshot, evidence in pairs:
            with self.subTest(snapshot=changed_snapshot), self.assertRaises(Hold):
                decide("review1", changed_snapshot, evidence)
        with self.assertRaises(Hold):
            decide("review2", snapshot, proof)

    def test_callback_cannot_approve_failed_case_or_replay_another_revision(self):
        self.build()
        first = inspect_revision(**self.inputs())
        for changes in (dict(verdict="pass", failed=[]), dict(evidence_ref="not-current"),
                        dict(target_sha=FIXED), dict(failed=[])):
            def reply(stage, payload):
                return dict(example_answer(stage, payload), **changes)

            with self.subTest(changes=changes), self.assertRaises(Hold):
                decide("review1", *first, exchange=reply)
