"""Isolated Desktop stages and a simulated Codex transport. No real CLI or network."""
import json
import time
from unittest.mock import patch

import test_stage
import test_stage_evidence
from thinkrelay import adapter, isolation, stage, stage_codex
from thinkrelay.adapter import digest, encode
from thinkrelay.validation import Hold

MODEL = "gpt-6.3-astra"
FILES = {**test_stage.IMPL, **test_stage.TEST}
DECISION = {"verdict": "accept", "reason": "none"}


class Fixture(test_stage_evidence.Base):
    def setUp(self):
        super().setUp()
        self.opus_configuration()
        self.scope["roles"]["reviewer"].update(model=MODEL, effort="high")
        self.scope["external_review"] = dict(adapter="codex", criteria="Check doubling",
                                             paths=sorted(FILES))
        self.scope["checks"] = self.scope["checks"][:1]
        self.scope["evidence"] = test_stage_evidence.POLICY
        self.orders = []
        self.fake = self.enterContext(patch.object(isolation, "exchange", side_effect=self.review))

    def review(self, item, prompt, check, authorize):
        check(starting=True)
        authorize(lambda: self.orders.append((item, prompt)))
        check()
        self.assertEqual(item["role"], "reviewer")
        self.assertEqual(item["adapter"], "codex")
        facts = {key: item[key] for key in ("vendor", "model", "effort", "run_id")}
        return dict(session_digest="b" * 64, begin_ns=2, end_ns=3, output=json.dumps(DECISION),
                    tool_uses=0, records=[dict(facts, source="thread/start", at_ns=1),
                                          dict(facts, source="thread/read", at_ns=4)])

    def build(self):
        self.begin()
        for name in ("implementation", "test"):
            self.submit(name)
        self.target = self.action("build")["target"]

    def request(self):
        self.build()
        with patch.object(stage.stage_runner, "execute", return_value=7):
            self.action("run", id="test")
        response = self.action("assign", slot="reviewer")
        self.assertEqual(response["external_review"]["state"], "awaiting_tp")
        self.assertNotIn("candidate", response)
        return self.preview()

    def preview(self):
        return stage_codex.preview(self.root, self.tp, self.rid)

    def run_review(self, plan, **options):
        return stage_codex.run(self.root, self.tp, self.rid, approved=plan,
                               normal_only=options.get("normal_only", True))

    def recover(self):
        return stage_codex.collect(self.root, self.tp, self.rid)


class Scope(Fixture):
    def test_requires_consent_for_all_and_only_generated_files(self):
        self.connect()
        cfg = self.scope["external_review"]
        for bad in ({"adapter": "claude-code"}, {"criteria": ""}, {"paths": ["src/core.py"]},
                    {"paths": [*FILES, "local.txt"]}, {"paths": [*FILES, "spec.txt"]},
                    {"paths": [*FILES, "src/core.py"]}, {"logs": True}):
            with self.subTest(bad=bad), patch.dict(cfg, bad), self.assertRaises(Hold):
                self.proposal()
        for other in ({"read": ["spec.txt"]}, {"write": ["extra.py"]},
                      {"model": "claude-opus-5-6"}, {"model": "other"}, {"effort": "low"}):
            with patch.dict(self.scope["roles"]["reviewer"], other), self.assertRaises(Hold):
                self.proposal()
        del self.scope["evidence"]
        with self.assertRaises(Hold):
            self.proposal()
        self.fake.assert_not_called()

    def test_new_pair_only(self):
        self.connect()
        plan = self.proposal()
        saved = json.loads(self.registry.read_bytes())
        del saved["data"]["manual_setup"]["codex_review_version"]
        saved["digest"] = digest(encode(saved["data"]))
        self.registry.write_bytes(encode(saved))
        with self.listener(), self.assertRaisesRegex(Hold, "new_connection_required"):
            self.issue(plan)

    def test_wrong_vendor_or_changed_contract(self):
        self.connect()
        plan = self.proposal()
        self.scope["external_review"]["criteria"] = "Different"
        with self.listener(), self.assertRaises(Hold):
            self.issue(plan)
        self.scope["external_review"]["criteria"] = "Check doubling"
        self.config.write_text(self.config.read_text().replace(MODEL, "gpt-other"))
        with self.assertRaises(Hold):
            self.proposal()
        self.fake.assert_not_called()

    def test_cannot_bypass_checks_or_start_a_claude_reviewer(self):
        self.build()
        with self.assertRaises(Hold):
            self.action("assign", slot="reviewer")
        with self.assertRaises(Hold):
            self.preview()
        with patch.object(stage.stage_runner, "execute", return_value=7):
            self.action("run", id="test")
        with self.assertRaises(Hold):
            self.preview()
        self.action("assign", slot="reviewer")
        for op, body in [("assign", dict(slot="reviewer")), ("started", dict(slot="reviewer", task="fake")),
                         ("review", dict(task="fake", target=self.target, verdict="accept",
                                         evidence=test_stage_evidence.AGENT)),
                         ("finish", {}), ("codex", {})]:
            with self.subTest(op=op), self.assertRaises(Hold):
                self.action(op, **body)
        with self.assertRaises(Hold):
            stage_codex.preview(self.root, self.bound, self.rid)
        self.fake.assert_not_called()


class Review(Fixture):
    def test_review_through_real_ledger_with_simulated_transport(self):
        plan = self.request()
        self.fake.assert_not_called()
        self.assertEqual(self.orders, [])
        expected = dict(files=FILES, criteria="Check doubling", checks_passed=True,
                        request_id=self.rid, base=self.base, target=self.target)
        prompt = plan["request"]["prompt"]
        self.assertEqual(json.loads(prompt.split("\n")[-1]), expected)
        for secret in ("private-row", "spec.txt", "double this", "hidden",
                       self.scope["acceptance"], str(self.root), "milliseconds"):
            self.assertNotIn(secret, prompt)
        report = self.run_review(plan)
        self.assertEqual(len(self.orders), 1)
        item, actual = self.orders[0]
        self.assertEqual(actual, prompt)
        self.assertEqual(item["prompt_sha256"], digest(prompt.encode()))
        self.assertEqual(item["additional_cost_limit"], 0)
        self.assertFalse(item["tools"])
        self.assertEqual(item["max_calls"], 1)
        self.assertEqual(report["external_review"]["state"], "reviewed")
        self.assertEqual(report["verdict"], "accept")
        self.assertEqual(report["reviews"], 1)
        seen = report["roles"]["reviewer"]["observed"]
        self.assertEqual((seen["model"], seen["effort"], seen["source"]), (MODEL, "high", "thread"))
        self.assertEqual(seen["tool_uses"], 0)
        self.assertIsNone(seen["tools_available"])
        self.assertEqual(self.action("status")["external_review"], report["external_review"])
        for action in (self.preview, lambda: self.run_review(plan), self.recover):
            with self.assertRaises(Hold):
                action()
        self.assertEqual(self.action("wait-review")["verdict"], "accept")
        answer = self.action("finish")
        self.assertEqual(answer["status"], "answered")
        with self.assertRaises(Hold):
            self.action("finish")
        result = stage.partner_command(self.root, self.tp, "stage-collect", self.rid)
        self.assertEqual(result["status"], "collected")
        for secret in ("Check doubling", "def twice", "private-row", "session_digest", "prompt_sha256",
                       item["approval"], "input.bin", "records", str(self.root)):
            self.assertNotIn(secret, json.dumps([report, answer, result]))
        self.fake.assert_called_once()

    def test_rejection_is_a_known_outcome(self):
        plan = self.request()
        with patch.dict(DECISION, verdict="reject", reason="boundary"):
            result = self.run_review(plan)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["external_review"]["reason"], "boundary")
        self.action("finish")
        self.assertEqual(stage.partner_command(self.root, self.tp, "stage-collect", self.rid)["verdict"], "reject")
        self.fake.assert_called_once()

    def test_mismatch_expiry_and_revocation_prevent_send(self):
        plan = self.request()
        with self.assertRaises(Hold):
            self.run_review(plan, normal_only=False)
        with self.assertRaises(Hold):
            self.run_review(dict(plan, request=dict(plan["request"], prompt="different")))
        with self.assertRaises(Hold):
            stage_codex.run(self.root, self.bound, self.rid, approved=plan, normal_only=True)
        with patch.object(time, "time", return_value=self.scope["expires_at"] + 1), self.assertRaises(Hold):
            self.run_review(plan)
        stage.partner_command(self.root, self.tp, "stage-stop", self.rid)
        with self.assertRaises(Hold):
            self.run_review(plan)
        self.fake.assert_not_called()

    def test_change_detected_during_preflight(self):
        plan = self.request()

        def conflict(item, prompt, check, authorize):
            stage.partner_command(self.root, self.tp, "stage-stop", self.rid)
            return self.review(item, prompt, check, authorize)

        self.fake.side_effect = conflict
        with self.assertRaises(Hold):
            self.run_review(plan)
        self.assertEqual(self.orders, [])

    def test_unknown_delivery_is_not_retried(self):
        plan = self.request()

        def interrupted(item, prompt, check, authorize):
            authorize(lambda: self.orders.append(item))
            raise KeyboardInterrupt

        self.fake.side_effect = interrupted
        with self.assertRaises(KeyboardInterrupt):
            self.run_review(plan)
        status = self.action("status")
        self.assertEqual(status["external_review"]["state"], "unconfirmed")
        for action in (self.preview, self.recover, lambda: self.run_review(plan),
                       lambda: self.action("finish"), lambda: self.action("assign", slot="reviewer")):
            with self.assertRaises(Hold):
                action()
        self.assertEqual(len(self.orders), 1)
        self.fake.assert_called_once()

    def test_verified_receipt_can_be_collected_after_interruption(self):
        plan = self.request()
        run = adapter.run

        def crash(*args, **kwargs):
            run(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(adapter, "run", side_effect=crash), self.assertRaises(KeyboardInterrupt):
            self.run_review(plan)
        self.assertEqual(self.recover()["verdict"], "accept")
        self.fake.assert_called_once()
        self.assertEqual(len(self.orders), 1)

    def test_no_free_text_or_claimed_metadata_accepted(self):
        plan = self.request()
        with patch.dict(DECISION, reason="none", vendor="OpenAI", details="forbidden"), self.assertRaises(Hold):
            self.run_review(plan)
        report = self.action("status")
        self.assertIsNone(report["verdict"])
        self.assertEqual(report["hold"], "review_unverified")
        self.assertEqual(report["external_review"]["state"], "unverified")
        self.assertNotIn("forbidden", json.dumps(report))
        with self.assertRaises(Hold):
            self.action("finish")

    def test_no_tool_evidence_no_verdict(self):
        plan = self.request()

        def missing(*args):
            result = self.review(*args)
            del result["tool_uses"]
            return result

        self.fake.side_effect = missing
        with self.assertRaises(Hold):
            self.run_review(plan)
        self.assertIsNone(self.action("status")["verdict"])

    def test_tool_observation_rejects_claims(self):
        plan = self.request()
        self.fake.side_effect = lambda *args: dict(self.review(*args), tool_uses=1)
        with self.assertRaises(Hold):
            self.run_review(plan)
        self.assertIsNone(self.action("status")["verdict"])

    def test_reviewer_profile_changes_at_last_moment(self):
        plan = self.request()
        self.stub.return_value = "a" * 64
        with self.assertRaises(Hold):
            self.run_review(plan)
        self.fake.assert_not_called()
        self.assertEqual(self.orders, [])

    def test_wrong_thread_observation_fails(self):
        plan = self.request()

        def mismatch(*args):
            result = self.review(*args)
            result["records"][-1]["effort"] = "low"
            return result

        self.fake.side_effect = mismatch
        with self.assertRaises(Hold):
            self.run_review(plan)
        with self.assertRaises(Hold):
            self.recover()
        self.assertIsNone(self.action("status")["verdict"])
        self.fake.assert_called_once()

    def test_codex_account_limit_is_terminal_without_fallback(self):
        plan = self.request()
        self.fake.side_effect = Hold("codex_limit_reached", "codex")
        with self.assertRaises(Hold):
            self.run_review(plan)
        report = self.action("status")
        self.assertIsNone(report["verdict"])
        self.assertEqual(report["external_review"]["state"], "not_sent")
        with self.assertRaises(Hold):
            self.run_review(plan)
        with self.assertRaises(Hold):
            self.action("assign", slot="reviewer")
        self.fake.assert_called_once()

    def test_interleaved_senders_do_not_double_submit(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        entered, finish = Event(), Event()
        plan = self.request()

        def parked(*args):
            entered.set()
            if not finish.wait(10):
                raise AssertionError("synchronization failure")
            return self.review(*args)

        self.fake.side_effect = parked
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.run_review, plan)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.action("status")["external_review"]["state"], "running")
                with self.assertRaises(Hold):
                    self.run_review(plan)
                with self.assertRaises(Hold):
                    self.recover()
            finally:
                finish.set()
            self.assertEqual(first.result()["verdict"], "accept")
        self.fake.assert_called_once()

    def test_invalid_response_cannot_be_reinterpreted_as_accept(self):
        plan = self.request()
        self.fake.side_effect = lambda *args: dict(
            self.review(*args), output='{"verdict":"reject","verdict":"accept","reason":"none"}')
        with self.assertRaises(Hold):
            self.run_review(plan)
        self.assertIsNone(self.action("status")["verdict"])
        with self.assertRaises(Hold):
            self.recover()

    def test_session_reuse_is_refused(self):
        plan = self.request()
        self.run_review(plan)
        self.action("finish")
        stage.partner_command(self.root, self.tp, "stage-collect", self.rid)
        self.rid = "another-review"
        with self.listener():
            stage.issue(self.root, self.tp, self.rid, self.scope, approved=self.proposal(),
                        decision_id="second", normal_only=True)
        self.hub("take", self.rid)
        self.hub("ack", self.rid)
        self.action("begin", evidence=test_stage_evidence.HUB)
        for name in ("implementation", "test"):
            self.action("assign", slot=name)
            self.action("started", slot=name, task="second-" + name)
            self.action("submit", slot=name, task="second-" + name, evidence=test_stage_evidence.AGENT,
                        files=test_stage.TEST if name == "test" else test_stage.IMPL)
        self.action("build")
        with patch.object(stage.stage_runner, "execute", return_value=7):
            self.action("run", id="test")
        self.action("assign", slot="reviewer")
        with self.assertRaises(Hold):
            self.run_review(self.preview())
        self.assertIsNone(self.action("status")["verdict"])

    def test_bound_candidate_rechecked_before_handoff(self):
        plan = self.request()

        def tamper(item, prompt, check, authorize):
            with patch.object(stage.candidate, "inspect_candidate", side_effect=Hold("changed", "candidate")):
                return self.review(item, prompt, check, authorize)

        self.fake.side_effect = tamper
        with self.assertRaises(Hold):
            self.run_review(plan)
        self.assertFalse(self.orders)
        self.assertIsNone(self.action("status")["verdict"])

    def test_stopped_stage_never_accepts_late_result(self):
        plan = self.request()

        def late(*args):
            result = self.review(*args)
            stage.partner_command(self.root, self.tp, "stage-stop", self.rid)
            return result

        self.fake.side_effect = late
        with self.assertRaises(Hold):
            self.run_review(plan)
        with self.assertRaises(Hold):
            self.recover()
        self.assertIsNone(self.action("status")["verdict"])
        self.assertEqual(len(self.orders), 1)

    def test_stop_marker_after_restart(self):
        plan = self.request()
        run = adapter.run

        def crash(*args, **kwargs):
            run(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(adapter, "run", side_effect=crash), self.assertRaises(KeyboardInterrupt):
            self.run_review(plan)
        with adapter.run_folder(self.root, plan["request"]["run_id"]) as fd:
            adapter._create(fd, "stop", b"stop\n")
        with self.assertRaises(Hold):
            self.recover()
        self.assertIsNone(self.action("status")["verdict"])
        self.fake.assert_called_once()
