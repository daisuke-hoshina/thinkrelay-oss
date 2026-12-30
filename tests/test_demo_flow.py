"""配布物の協働デモを、毎回新しい合成案件だけで検査する。"""

from contextlib import chdir, closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Lock
import unittest
from unittest.mock import patch

from thinkrelay import Ledger
from thinkrelay.demo import run
from thinkrelay.demo_setup import REPO, git, head, source
from thinkrelay.validation import Deny, Hold
from thinkrelay.worktrees import preview


def answer(stage, payload):
    """手書きの仕様解答。アダプターの模範解答や expected に頼らない。"""
    if stage == "aggregate":
        return dict(select="failed", field="job_id", order="input", invalid="reject")
    if stage == "fix":
        return dict(no_failures="empty")
    expected = {"mixed": ["C", "B"], "all-success": [], "empty": [], "unicode": ["雪", " 雪 "]}
    if stage == "tests":
        return dict(expectations={item["case"]: expected.get(item["case"])
                                  for item in payload["inputs"]})
    failed = []
    for result in payload["results"]:
        ids = expected.get(result["case"])
        if ids is None:
            ok = result["code"] == 2 and not result["output"] and result["stderr"]
        else:
            ok = result["code"] == 0 and json.loads(result["output"]) == ids and not result["stderr"]
        if not ok:
            failed.append(result["case"])
    snapshot = payload["snapshot"]
    return dict(target_sha=snapshot["target_sha"], evidence_ref=snapshot["evidence_ref"],
                verdict="reject" if failed else "pass", failed=failed)


class DemoFlow(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "synthetic project"

    def evidence(self, ref):
        data = (self.folder / "inbox" / ref).read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), ref)
        return json.loads(data)

    def reopen(self):
        registry = json.loads((self.folder / "registry.json").read_bytes())
        hub = json.loads((self.folder / "hub.json").read_bytes())
        return Ledger(registry, hub)

    def assert_stored_report(self, result):
        report = result["report"]
        body = report["payload"]
        for key in ("changes", "worktrees", "decisions_needed", "uncollected"):
            self.assertEqual(body[key], result[key])
        self.assertEqual(body["decisions_needed"], ["merge", "push"])
        changes = body["changes"]
        self.assertTrue(changes["defect"] and changes["correction"])
        self.assertEqual(changes["fix_ref"], result["fix"]["commit_sha"])
        for field in ("failed_case", "checked_cases", "failed_job_ids"):
            self.assertEqual(changes[field], result[field])
        for key, review in zip(("initial", "corrected"), result["reviews"], strict=True):
            info = changes[key]
            for field in ("review_id", "evidence_ref", "verdict"):
                self.assertEqual(info[field], review[field])
            self.assertEqual(info["target_sha"], review["snapshot"]["target_sha"])
            proof = self.evidence(info["evidence_ref"])
            self.assertEqual(info["checked_cases"], len(proof["results"]))
            self.assertEqual(info["failed"], proof["failed"])
            self.assertEqual(info["all_success_output"], ["A"] if key == "initial" else [])
        with chdir(self.folder):
            ledger = self.reopen()
            self.assertEqual([m for m in ledger.outbox() if m["kind"] == "report"], [report])
            observations = {path: dict(running=False, shared=False)
                            for path in ("src/aggregate", "src/tests")}
            self.assertEqual(body["worktrees"], preview(ledger, repository=REPO,
                                                       observations=observations))

    def test_one_report_bound_to_actual_commits_and_evidence(self):
        result = run(self.folder)
        self.assert_stored_report(result)
        json.dumps(result)
        rid = result["request_id"]
        self.assertTrue(result["overlap"])
        self.assertEqual(result["launches"], {"aggregate": 1, "tests": 1})
        self.assertEqual(result["uncollected"], [])
        self.assertEqual(result["reports"], 1)
        self.assertTrue(result["complete"] and result["matched"])
        self.assertFalse(result["merge_authorized"] or result["push_authorized"])
        self.assertEqual(result["failed_job_ids"], ["C", "B"])
        self.assertEqual(result["verdicts"], ["reject", "pass"])
        first, current = result["reviews"]
        self.assertEqual(first["findings"][0]["reproduction_ref"], "all-success")
        self.assertEqual(current["previous_id"], first["review_id"])
        self.assertEqual(current["fix_ref"], result["fix"]["commit_sha"])
        self.assertEqual(result["late"]["reason"], "stale_review")
        self.assertTrue(result["pending_after_late_pass"])
        self.assertEqual(result["report"]["request_id"], rid)
        self.assertEqual(result["report"]["payload"]["snapshot"], current["snapshot"])
        self.assertEqual(result["candidates"], [])
        repos = {row["path"] for row in result["worktrees"]["protected"]}
        self.assertEqual(repos, {REPO, "src/aggregate", "src/tests"})

        repo = self.folder / REPO
        self.assertEqual(head(repo, "main"), first["snapshot"]["base_sha"])
        self.assertEqual(head(repo, "candidate"), current["snapshot"]["target_sha"])
        self.assertNotEqual(first["snapshot"]["target_sha"], current["snapshot"]["target_sha"])
        self.assertEqual(git(repo, "ls-tree", "main"), "")
        for row in (first, current):
            snapshot = row["snapshot"]
            proof = self.evidence(snapshot["evidence_ref"])
            self.assertEqual(proof["failed"], ["all-success"] if row == first else [])
            self.assertEqual(len(proof["results"]), result["checked_cases"])
            self.assertEqual(proof["diff"], git(repo, "diff", "main", snapshot["target_sha"]))
            cases = git(repo, "show", snapshot["target_sha"] + ":cases.json")
            self.assertEqual(hashlib.sha256(cases.encode()).hexdigest(), snapshot["conditions_ref"])
        for task, job in zip(result["tasks"], result["runs"], strict=True):
            self.assertEqual(task["run_id"], job["run_id"])
            self.assertEqual(task["review_ref"], current["review_id"])
            self.assertEqual(task["tests_ref"], current["snapshot"]["evidence_ref"])
            self.assertEqual(task["request_id"], rid)
            self.assertEqual(self.evidence(task["evidence_ref"])["commit_sha"], job["commit_sha"])
            git(repo, "merge-base", "--is-ancestor", job["commit_sha"], first["snapshot"]["target_sha"])
        git(repo, "merge-base", "--is-ancestor", current["fix_ref"], "candidate")

        # 再開後に検査証拠の版が変われば旧合格も送信待ちも再利用できない。
        with chdir(self.folder):
            ledger = self.reopen()
            self.assertIn(result["report"], ledger.outbox())
            with self.assertRaisesRegex(Deny, "review_mismatch"):
                ledger.check_integration(rid, source(ledger.project, "p"),
                                         dict(current["snapshot"], evidence_ref="changed"),
                                         review_id=current["review_id"])
            ledger = self.reopen()
            self.assertFalse(ledger.progress(rid)["complete"])
            self.assertEqual(ledger.review_history(rid)[-1]["state"], "invalidated")
            self.assertFalse(any(m["kind"] == "report" for m in ledger.outbox()))

    def test_handwritten_exchange(self):
        requests = []
        lock = Lock()

        def exchange(stage, payload):
            with lock:
                requests.append((stage, payload))
            return answer(stage, payload)

        result = run(self.folder, exchange=exchange)
        self.assert_stored_report(result)
        self.assertEqual(len(requests), 5)
        self.assertEqual({name for name, _ in requests[:2]}, {"aggregate", "tests"})
        self.assertEqual([name for name, _ in requests[2:]], ["review1", "fix", "review2"])
        for name, message in requests:
            self.assertEqual(name, message["stage"])
            self.assertEqual(message["request_id"], result["request_id"])
        self.assertEqual(requests[3][1]["dispatch_id"], result["fix"]["dispatch_id"])
        self.assertEqual(result["fix"]["dispatch_id"], result["runs"][0]["dispatch_id"])
        self.assertEqual(result["verdicts"], ["reject", "pass"])
        self.assertEqual(result["reports"], 1)

    def test_pending_only_independent_worker_runs(self):
        result = run(self.folder, pending=True)
        self.assertEqual(result["launches"], {"aggregate": 0, "tests": 1})
        self.assertEqual(result["uncollected"], ["aggregate"])
        self.assertEqual(result["reports"], 0)
        self.assertFalse(result["complete"])
        self.assertIsNone(result["report"])
        with chdir(self.folder):
            self.assertFalse(any(m["kind"] == "report" for m in self.reopen().outbox()))
        self.assertIsNone(result["failed_job_ids"])
        self.assertEqual(result["reviews"], [])
        self.assertEqual(result["tasks"][1]["state"], "reported")
        self.assertEqual(result["exceptions"][0]["decision_to"], "thinking_partner")
        self.assertIn("uncollected", result["protected"]["src/aggregate"])
        self.assertNotIn("uncollected", result["protected"]["src/tests"])
        timeline = result["timeline"]
        self.assertEqual([t["seconds"] for t in timeline], [59, 60, 659, 660])
        self.assertEqual([t["investigating"] for t in timeline], [False, True, True, True])
        self.assertEqual([t["escalated"] for t in timeline], [False, False, False, True])
        self.assertNotEqual(timeline[1]["hub"], timeline[-1]["hub"])
        self.assertIsNone(timeline[-1]["ack_at"])
        self.assertEqual(timeline[1]["reconcile_started_at"], timeline[-1]["reconcile_started_at"])
        delay = (datetime.fromisoformat(timeline[-1]["reconcile_started_at"])
                 - datetime.fromisoformat(timeline[0]["first_sent_at"]))
        self.assertEqual(delay.total_seconds(), 60)

    def test_report_failure_rolls_back_final_verification(self):
        with patch("thinkrelay.demo._preview", side_effect=Hold("preview_unavailable", "worktrees")):
            with self.assertRaisesRegex(Hold, "preview_unavailable"):
                run(self.folder)
        path = self.folder / "store/thinkrelay.sqlite3"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            states = [row[0] for row in db.execute("SELECT state FROM tasks ORDER BY rowid")]
            self.assertEqual(states, ["verified", "reported"])
            replies = [json.loads(row[0]) for row in db.execute("SELECT body FROM outbox")]
            self.assertFalse(any(m["kind"] == "report" for m in replies))

    def test_failure_breaks_rendezvous(self):
        from thinkrelay.demo import perform

        def unavailable(stage, *args, **kwargs):
            if stage == "tests":
                raise Hold("unavailable", "tests")
            return perform(stage, *args, **kwargs)

        with patch("thinkrelay.demo.perform", unavailable):
            with self.assertRaisesRegex(Hold, "unavailable"):
                run(self.folder)

    def test_invalid_answer_never_becomes_a_report(self):
        def exchange(stage, payload):
            if stage == "aggregate":
                return {"select": "success"}
            return answer(stage, payload)

        with self.assertRaises(Hold):
            run(self.folder, exchange=exchange)
        self.assertFalse((self.folder / REPO / "jobs.py").exists())

    def test_require_new_absolute_folder(self):
        with self.assertRaises(Hold):
            run(Path("relative"))
        self.folder.mkdir()
        with self.assertRaises(FileExistsError):
            run(self.folder)
        self.assertEqual(list(self.folder.iterdir()), [])
        with self.assertRaises(Hold):
            run(self.folder / ".." / "outside")
