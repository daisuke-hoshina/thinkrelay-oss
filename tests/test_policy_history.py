"""権限・旧式レビュー・実行結果を後から取り違えないための回帰検査。"""

from contextlib import chdir
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from thinkrelay import Ledger
from thinkrelay.governance import Governance
from thinkrelay.validation import Refusal
from test_ledger import CHECKS, REVISIONS, project, source


def receipt(run_id, **values):
    return dict(dict(run_id=run_id, external_id="external", evidence_ref="proof",
                     exit_code=0, artifact_ref="output", checked=True,
                     expected_count=1, actual_count=1, cost=1), **values)


class PolicyHistoryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(root))
        self.project = project(root)
        self.project["members"]["h"]["grants"]["execute"] = "store"
        self.project["members"]["p"]["grants"]["approve"] = "inbox"
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        self.open(create=True)
        self.scope = dict(project_id="A", request_id="job", task_id="build", target="local",
                          operation="check", data_ref="fixture", input_ref="v1")
        self.decision = dict(**self.scope, actor="h", kind="approved", decision_id="D",
                             source_ref="human", cases=["one", "two"], limit=2, max_cost=5,
                             budget=10, stop_rule="finish_inflight", expires_at="2026-01-01T00:10:00Z")
        self.job = dict(**self.scope, case="one", cost=5, attempt=1)
        self.envelope = dict(schema_version=1, project_id="A", request_id="job", recipient="h",
                             sent_at="2026-01-01T00:00:00Z")
        self.refs = dict(scope_ref="src", spec_ref="spec", policy_ref="policy",
                         deadline="2026-01-01T01:00:00Z")

    def open(self, create=False):
        registry = dict(schema_version=1, projects={"A": self.project})
        self.ledger = Ledger(registry, source("h"), create=create, clock=lambda: self.now)
        self.g = Governance(self.ledger)

    def request(self, review=False):
        payload = dict(**self.refs, goal_ref="goal", exclusions_ref="excluded", criteria_ref="criteria",
                       review_required=review, task_ids=["build"])
        self.ledger.receive(dict(self.envelope, sender="p", message_id="request", reply_to=None,
                                 kind="request", payload=payload), source("p"))

    def reviewed(self):
        self.request(review=True)
        base = dict(self.envelope, dispatch_id="assign", task_id="build", owner_generation=2, attempt=1)
        dispatch = dict(base, kind="dispatch", sender="h", recipient="s", message_id="send",
                        reply_to="request", payload=dict(self.refs, depends_on=[]))
        self.ledger.receive(dispatch, source("h"))
        self.ledger.start("assign", lambda _: "build-run", cost=0)
        result = dict(run_id="build-run", evidence_ref="built", artifact_ref="patch",
                      target_sha=REVISIONS["target_sha"])
        self.ledger.receive(dict(base, kind="result", sender="s", message_id="result",
                                 reply_to="send", payload=result), source("s"))
        review = dict(**REVISIONS, verdict="pass", evidence_ref="reviewed")
        self.ledger.receive(dict(base, kind="review", sender="r", message_id="review",
                                 reply_to="result", payload=review), source("r"))
        self.ledger.verify("assign", **CHECKS, review_ref="reviewed")

    def reserve(self):
        self.g.record(source("p"), self.decision)
        return self.g.reserve("D", self.job)["run_id"]

    def blocked(self, run_id, reason):
        launches = []
        with self.assertRaisesRegex(Refusal, reason):
            self.g.execute(run_id, lambda *args: launches.append(args))
        self.assertEqual(launches, [])
        self.assertEqual(self.g.status("D")["used"], 0)

    def test_review_target_changed_then_restored_before_approval(self):
        self.reviewed()
        task = self.project["task"]
        task["target_sha"] = "c" * 40
        self.ledger.status("job")
        task.update(REVISIONS)
        self.ledger.status("job")
        self.open()
        self.g.record(source("p"), self.decision)
        with self.assertRaisesRegex(Refusal, "revision_mismatch"):
            self.g.reserve("D", self.job)

    def test_old_reviewer_later_listed_as_implementer(self):
        self.reviewed()
        run_id = self.reserve()
        self.project["task"]["implementers"].append("A-r")
        self.ledger.status("job")
        self.project["task"]["implementers"] = ["A-s"]
        self.blocked(run_id, "self_review")

    def test_restoring_grant_does_not_revalidate_old_decision(self):
        self.request()
        run_id = self.reserve()
        grants = self.project["members"]["h"]["grants"]
        grants.pop("execute")
        self.ledger.status("job")
        grants["execute"] = "store"
        self.ledger.status("job")
        self.open()
        self.blocked(run_id, "authority_changed")

    def test_expiry_observed_even_if_operation_was_refused(self):
        self.request()
        run_id = self.reserve()
        self.now += timedelta(minutes=10)
        with self.assertRaisesRegex(Refusal, "duplicate_execution"):
            self.g.reserve("D", self.job)
        self.now -= timedelta(minutes=5)
        self.open()
        self.blocked(run_id, "expired")
        self.assertEqual(self.g.status("D")["remaining"], 0)

    def test_stopped_reservation_then_withdrawn_is_never_claimed(self):
        self.request()
        run_id = self.reserve()
        (self.ledger.path.parent / "STOP").symlink_to("missing")
        self.assertEqual(self.g.status("D")["hold_reason"], "emergency_stop")
        self.blocked(run_id, "emergency_stop")
        self.g.revoke(source("p"), "D", "withdrawn")
        self.blocked(run_id, "revoked")

    def test_partial_failed_receipt_cannot_be_replaced_by_success(self):
        self.request()
        run_id = self.reserve()
        failed = receipt(run_id, exit_code=7)
        failed.pop("run_id")
        self.assertEqual(self.g.execute(run_id, lambda *_: failed)["state"], "unknown")
        self.open()
        with self.assertRaisesRegex(Refusal, "receipt_conflict"):
            self.g.reconcile(run_id, receipt(run_id))
        self.assertEqual(self.g.status("D")["runs"][0]["receipt"]["exit_code"], 7)
        self.assertTrue(self.g.status("D")["unknown"])

    def test_unknown_holds_second_reservation_until_consistent_recovery(self):
        self.request()
        run_id = self.reserve()
        second = self.g.reserve("D", dict(self.job, case="two"))["run_id"]
        with self.assertRaises(SystemExit):
            self.g.execute(run_id, lambda *_: exit_process())
        self.open()
        with self.assertRaisesRegex(Refusal, "execution_unknown"):
            self.g.execute(second, lambda *_: None)
        self.g.reconcile(run_id, receipt(run_id))
        result = self.g.execute(second, lambda key, _: receipt(key, external_id="ext2", evidence_ref="proof2"))
        self.assertEqual(result["state"], "verified")
        self.assertEqual(self.g.status("D")["spent"], 10)

    def cost_fixture(self):
        self.request()
        self.decision.update(limit=3, budget=15, cases=["one", "two", "three"])
        first = self.reserve()
        self.second = self.g.reserve("D", dict(self.job, case="two"))["run_id"]
        return first

    def check_cost_hold(self, original, reason):
        run_id = original["run_id"]
        self.open()
        # 同じ正当な証拠や承認の再送では、元の記録も保留も変わらない。
        self.assertEqual(self.g.reconcile(run_id, original["receipt"]), original)
        self.assertTrue(self.g.record(source("p"), self.decision)["duplicate"])
        launches = []
        with self.assertRaisesRegex(Refusal, reason):
            self.g.execute(self.second, lambda *args: launches.append(args))
        with self.assertRaisesRegex(Refusal, reason):
            self.g.reserve("D", dict(self.job, case="three"))
        self.assertEqual(launches, [])
        status = self.g.status("D")
        self.assertEqual(status["hold_reason"], reason)
        self.assertEqual(status["runs"][0], original)
        self.assertEqual((status["used"], status["spent"], status["reserved"],
                          status["reserved_cost"], status["remaining"]), (1, 5, 1, 5, 0))
        self.assertEqual(status["cost_hold"]["run_id"], run_id)
        return status["cost_hold"]["observation"]

    def test_verified_then_excess_cost_keeps_original_evidence_and_holds_approval(self):
        key = self.cost_fixture()
        original = self.g.execute(key, lambda *_: receipt(key, cost=5))
        self.assertEqual(original["state"], "verified")
        self.assertEqual(self.g.reconcile(key, original["receipt"]), original)
        self.assertIsNone(self.g.status("D")["hold_reason"])
        with self.assertRaisesRegex(Refusal, "cost_exceeded"):
            self.g.reconcile(key, receipt(key, cost=6))
        self.assertEqual(self.check_cost_hold(original, "cost_exceeded")["cost"], 6)

    def test_failed_then_partial_lower_cost_also_holds_approval(self):
        key = self.cost_fixture()
        original = self.g.execute(key, lambda *_: receipt(key, exit_code=1))
        self.assertEqual(original["state"], "failed")
        with self.assertRaisesRegex(Refusal, "cost_conflict"):
            self.g.reconcile(key, {"cost": 0})
        self.assertEqual(self.check_cost_hold(original, "cost_conflict"), {"cost": 0})

    def test_reconcile_first_and_late_partial_response_with_multiple_conflicts(self):
        key = self.cost_fixture()
        original = {}

        def launch(run_id, job):
            original.update(self.g.reconcile(run_id, receipt(run_id)))
            return dict(run_id=run_id, cost=2**64, external_id="different", evidence_ref="not a ref",
                        arbitrary="private")

        with self.assertRaisesRegex(Refusal, "cost_exceeded"):
            self.g.execute(key, launch)
        observation = self.check_cost_hold(original, "cost_exceeded")
        self.assertEqual(observation, dict(run_id=key, cost=2**64, external_id="different"))

    def test_wrong_run_does_not_attach_cost_to_finished_job(self):
        key = self.cost_fixture()
        self.g.execute(key, lambda *_: receipt(key))
        with self.assertRaises(Refusal):
            self.g.reconcile(key, receipt("elsewhere", cost=6))
        self.assertIsNone(self.g.status("D")["cost_hold"])
        result = self.g.execute(self.second, lambda k, _: receipt(k, external_id="ext2", evidence_ref="proof2"))
        self.assertEqual(result["state"], "verified")

    def test_malformed_late_fee_is_not_saved_as_a_known_amount(self):
        key = self.cost_fixture()
        original = self.g.execute(key, lambda *_: receipt(key))
        for cost in (11.5, "private", True, None, -1):
            with self.subTest(cost=cost), self.assertRaisesRegex(Refusal, "cost_unverified"):
                self.g.reconcile(key, dict(run_id=key, cost=cost))
        self.assertEqual(self.check_cost_hold(original, "cost_unverified"), dict(run_id=key))


def exit_process():
    raise SystemExit
