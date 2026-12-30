"""M04 の不明、異常終了、消費の確定、照合と応答の再送を検査する。"""

from govern_support import GovernanceCase, job, receipt
from thinkrelay.validation import Refusal


class RecoveryTests(GovernanceCase):
    def independent(self, number):
        # 不明な実行の影響を混ぜないため、別判断と別入力版を用いる。
        decision_id, data = f"extra-{number}", f"input-{number}"
        self.record(decision_id=decision_id, source_ref=f"extra-source-{number}", input_ref=data)
        key = self.g.reserve(decision_id, job(input_ref=data))["run_id"]
        return decision_id, key

    def assert_consumed(self, decision_id, key, state):
        status = self.g.status(decision_id)
        self.assertEqual([(r["run_id"], r["state"]) for r in status["runs"]], [(key, state)])
        self.assertEqual((status["used"], status["reserved"], status["spent"], status["reserved_cost"]),
                         (1, 0, 10, 0))
        self.blocked(key)

    def test_timeout_reserves_no_second_launch_even_with_changed_ids(self):
        key = self.start(limit=2, budget=20)
        self.assertEqual(self.g.execute(key, self.lost)["state"], "unknown")
        self.reopen()
        self.run_state(key, "unknown")
        self.totals(used=1, spent=10, remaining=1)
        self.blocked(key)
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(case="two"))
        self.record(decision_id="D2", source_ref="human-2")
        with self.assertRaises(Refusal):
            self.g.reserve("D2", job(cost=0))
        independent = self.g.reserve("D2", job(case="two"))["run_id"]
        self.assertEqual(self.g.execute(independent, self.launch)["state"], "verified")
        self.assertEqual(self.calls, [(key, job()), (independent, job(case="two"))])

    def test_unknown_holds_already_reserved_sibling_until_checked(self):
        first = self.start(limit=2, budget=20)
        second = self.reserve(case="two")
        self.assertEqual(self.g.execute(first, self.lost)["state"], "unknown")
        self.reopen()
        self.blocked(second)
        self.assertEqual(self.calls, [(first, job())])
        self.assertEqual(self.g.status("D1")["used"], 1)

    def test_launch_exception_is_persisted_and_not_retried(self):
        key = self.start()

        def fail(rid, data):
            self.calls.append((rid, data))
            raise ValueError("synthetic adapter failure")

        self.assertEqual(self.g.execute(key, fail)["state"], "unknown")
        self.reopen()
        self.assert_consumed("D1", key, "unknown")
        self.assertEqual(self.calls, [(key, job())])

    def test_late_receipt_is_idempotent_and_cannot_be_changed(self):
        key = self.start()
        self.g.execute(key, self.lost)
        self.reopen()
        with self.assertRaises(Refusal):
            self.g.reconcile(key, receipt("foreign"))
        self.run_state(key, "unknown")
        for _ in range(2):
            self.g.reconcile(key, receipt(key))
            self.reopen()
            self.assert_consumed("D1", key, "verified")
        for changed in (dict(evidence_ref="other"), dict(exit_code=2),
                        dict(expected_count=2, actual_count=2), dict(artifact_ref="other")):
            with self.subTest(changed=changed), self.assertRaises(Refusal):
                self.g.reconcile(key, receipt(key, **changed))
        self.assert_consumed("D1", key, "verified")
        self.assertEqual(self.calls, [(key, job())])

    def test_cannot_reconcile_before_launch(self):
        key = self.start()
        with self.assertRaises(Refusal):
            self.g.reconcile(key, receipt(key))
        self.run_state(key, "reserved")
        self.totals(reserved=1, reserved_cost=10)
        self.assertEqual(self.calls, [])

    def test_verified_late_evidence_removes_hold_on_other_case(self):
        key = self.start(limit=2, budget=20)
        self.g.execute(key, self.lost)
        self.g.reconcile(key, receipt(key))
        self.reopen()
        self.assertEqual(self.g.execute(self.reserve(case="two"), self.launch)["state"], "verified")
        self.totals(used=2, spent=20, remaining=0)

    def test_stop_and_revocation_preserve_unknown_and_allow_reconciliation(self):
        key = self.start(limit=2, budget=20)
        self.g.execute(key, self.lost)
        self.g.revoke(self.partner, "D1", "revoke-after-timeout")
        self.stop.touch()
        self.reopen()
        self.run_state(key, "unknown")
        self.totals(used=1, spent=10, revoked=True, remaining=0)
        self.g.reconcile(key, receipt(key))
        self.run_state(key, "verified")
        self.totals(used=1, spent=10, revoked=True, remaining=0)
        self.blocked(key)

    def test_nonzero_exit_failed_check_or_wrong_count_are_failures(self):
        for index, changes in enumerate((dict(exit_code=1), dict(checked=False),
                                         dict(actual_count=0), dict(expected_count=2))):
            with self.subTest(changes=changes):
                decision_id, key = self.independent(index)
                result = self.g.execute(key, lambda rid, data: dict(self.launch(rid, data), **changes))
                self.assertEqual(result["state"], "failed")
                self.reopen()
                self.assert_consumed(decision_id, key, "failed")
                with self.assertRaises(Refusal):
                    self.g.reconcile(key, receipt(key))
                self.assert_consumed(decision_id, key, "failed")

    def test_incomplete_receipt_never_verifies_or_refunds(self):
        for index, field in enumerate(receipt("sample")):
            with self.subTest(field=field):
                decision_id, key = self.independent(index)

                def incomplete(rid, data):
                    result = self.launch(rid, data)
                    del result[field]
                    return result

                self.assertEqual(self.g.execute(key, incomplete)["state"], "unknown")
                self.reopen()
                self.assert_consumed(decision_id, key, "unknown")

    def test_untrustworthy_receipt_types_are_unknown(self):
        variants = (dict(run_id="other"), dict(external_id=None), dict(evidence_ref="../other"),
                    dict(artifact_ref=None), dict(exit_code=False), dict(expected_count=True),
                    dict(actual_count=True), dict(checked=1), dict(cost=False), dict(cost=None),
                    dict(cost=-1), dict(expected_count=0, actual_count=0))
        for index, changes in enumerate(variants):
            with self.subTest(changes=changes):
                decision_id, key = self.independent(index)
                result = self.g.execute(key, lambda rid, data: dict(self.launch(rid, data), **changes))
                self.assertEqual(result["state"], "unknown")
                self.reopen()
                self.assert_consumed(decision_id, key, "unknown")

    def test_incomplete_cost_requires_same_external_execution(self):
        key = self.start()
        self.g.execute(key, lambda rid, data: dict(self.launch(rid, data), cost=None))
        self.reopen()
        self.assert_consumed("D1", key, "unknown")
        self.g.reconcile(key, receipt(key))
        self.assert_consumed("D1", key, "verified")

    def test_incomplete_cost_cannot_be_supplemented_by_another_execution(self):
        key = self.start()
        self.g.execute(key, lambda rid, data: dict(self.launch(rid, data), cost=None))
        self.reopen()
        with self.assertRaises(Refusal):
            self.g.reconcile(key, receipt(key, external_id="not-the-original"))
        self.assert_consumed("D1", key, "unknown")

    def test_receipt_above_reservation_cannot_be_downgraded(self):
        self.record(limit=2, budget=20)
        key = self.reserve(cost=4)
        outcome = self.g.execute(key, lambda rid, data: dict(self.launch(rid, data), cost=5))
        self.assertEqual(outcome["state"], "unknown")
        self.reopen()
        try:
            self.g.reconcile(key, receipt(key, cost=4))
        except Refusal:
            pass
        self.run_state(key, "unknown")
        self.totals(used=1, spent=4)
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(case="two"))

    def test_external_identity_or_evidence_cannot_be_shared_across_runs(self):
        first = self.start()
        self.g.execute(first, self.launch)
        for index, field in enumerate(("external_id", "evidence_ref")):
            with self.subTest(field=field):
                decision_id, key = self.independent(index)
                reused = {field: receipt(first)[field]}
                outcome = self.g.execute(key, lambda rid, data: dict(self.launch(rid, data), **reused))
                self.assertEqual(outcome["state"], "unknown")
                self.reopen()
                self.assert_consumed(decision_id, key, "unknown")
                self.assert_consumed("D1", first, "verified")

    def test_cannot_reuse_external_identity_or_evidence_in_reconciliation(self):
        first = self.start()
        self.g.execute(first, self.launch)
        for index, field in enumerate(("external_id", "evidence_ref")):
            with self.subTest(field=field):
                decision_id, key = self.independent(index)
                self.g.execute(key, self.lost)
                with self.assertRaises(Refusal):
                    self.g.reconcile(key, receipt(key, **{field: receipt(first)[field]}))
                self.reopen()
                self.assert_consumed(decision_id, key, "unknown")
                self.assert_consumed("D1", first, "verified")

    def test_known_identifiers_on_unresolved_runs_cannot_be_reused(self):
        first = self.start()
        result = self.g.execute(first, lambda rid, data: dict(self.launch(rid, data), cost=None))
        self.assertEqual(result["state"], "unknown")
        self.reopen()
        for index, field in enumerate(("external_id", "evidence_ref")):
            with self.subTest(field=field):
                decision_id, key = self.independent(index)
                shared = {field: receipt(first)[field]}
                result = self.g.execute(key, lambda rid, data: dict(self.launch(rid, data), **shared))
                self.assertEqual(result["state"], "unknown")
                self.assert_consumed(decision_id, key, "unknown")
