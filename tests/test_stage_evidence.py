"""Owner-approved reporting policies. All app observations are synthetic."""

from unittest.mock import patch
import os
import unittest

import test_stage
from thinkrelay import stage, stage_evidence, stage_runner
from thinkrelay.validation import Hold

HUB = dict(model="claude-opus-5-6", model_source="owner_setting", requested_effort="high",
           effort=None, effort_source="unavailable")
AGENT = dict(HUB, model_source="agent_report", tools_available=True, tool_uses=0, tool_source="agent_report")
POLICY = dict(effort="requested", tools="unused", quarantine=True)


class Policy(unittest.TestCase):
    def assess(self, observation, policy=POLICY):
        return stage_evidence.assess(test_stage.OBSERVED, observation, policy)

    def test_unknown_is_not_mismatch_or_measurement(self):
        info, reasons = self.assess(AGENT)
        self.assertEqual(reasons, [])
        self.assertIsNone(info["effort"])
        self.assertEqual(info["requested_effort"], "high")
        self.assertTrue(info["tools_available"])
        self.assertEqual(info["tool_uses"], 0)
        strict = dict(POLICY, effort="observed")
        self.assertEqual(self.assess(AGENT, strict)[1], ["effort_unobserved"])
        self.assertFalse(self.assess(dict(AGENT, effort="high", effort_source="execution_record"), strict)[1])

    def test_fail_closed(self):
        for extra, reason in [
            (dict(model=None, model_source="unavailable"), "model_unverified"),
            (dict(model="other"), "model_mismatch"),
            (dict(requested_effort=None), "effort_request_unverified"),
            (dict(requested_effort="medium"), "effort_request_mismatch"),
            (dict(effort="low", effort_source="execution_record"), "effort_mismatch"),
            (dict(tool_uses=1), "tool_used"),
            (dict(tool_uses=None, tool_source="unavailable"), "tool_usage_unknown"),
        ]:
            self.assertIn(reason, self.assess(dict(AGENT, **extra))[1])
        for extra in [dict(effort="high"), dict(tool_uses=False), dict(tool_uses=-1),
                      dict(tools_available=1), dict(raw="secret"), dict(tool_source="unavailable")]:
            with self.assertRaises(Hold):
                self.assess(dict(AGENT, **extra))
        with self.assertRaisesRegex(Hold, "tool_isolation_unverified"):
            stage_evidence.validate_policy(dict(POLICY, tools="disabled"))


class Base(test_stage.Fixture):
    def begin(self, *, strict=False, keep=True):
        self.connect()
        self.scope["evidence"] = dict(POLICY, effort="observed" if strict else "requested", quarantine=keep)
        with self.listener():
            self.issue()
        self.hub("take", self.rid)
        self.hub("ack", self.rid)
        report = self.action("status")
        self.assertEqual(report["approval"]["source"], "trusted_tp")
        self.assertEqual(report["approval"]["extra_cost_limit"], 0)
        self.assertTrue(report["approval"]["active"])
        self.assertNotIn("decision_ref", str(report))
        self.action("begin", evidence=dict(HUB, effort="high", effort_source="execution_record")
                    if strict else HUB)
        for name in ("test", "implementation"):
            brief = self.action("assign", slot=name)
            self.assertEqual(brief["evidence_policy"], self.scope["evidence"])
            self.action("started", slot=name, task=name)

    def submit(self, slot, evidence=AGENT, op="submit"):
        return self.action(op, slot=slot, task=slot, evidence=evidence,
                           files=test_stage.TEST if slot == "test" else test_stage.IMPL)

    def complete(self):
        self.begin()
        for name in ("test", "implementation"):
            self.submit(name)
        target = self.action("build")["target"]
        for check in self.scope["checks"]:
            self.action("run", id=check["id"])
        self.action("assign", slot="reviewer")
        self.action("started", slot="reviewer", task="another")
        self.action("review", task="another", target=target, verdict="accept", evidence=AGENT)
        report = stage.partner_command(self.root, self.tp, "stage-collect", self.rid)
        self.assertEqual(report["status"], "collected")
        self.assertFalse(report["approval"]["active"])
        self.assertEqual(report["reviews"], 1)
        for role in report["roles"].values():
            self.assertIsNone(role["observed"]["effort"])
            self.assertEqual(role["observed"]["requested_effort"], "high")
        self.assertFalse((self.root / "src").exists())


class Stages(Base):
    def test_completed(self):
        with patch.object(stage_runner, "execute", return_value=1):
            self.complete()

    def test_unknown_under_strict_quarantines_and_allows_only_existing_returns(self):
        self.begin(strict=True)
        hold = self.submit("test")
        self.assertEqual(hold["hold"], "effort_unobserved")
        self.assertEqual(hold["archive_allowed"], ["implementation"])
        self.assertFalse(hold["approval"]["active"])
        self.assertEqual(hold["hold_detail"]["phase"], "submit")
        self.assertEqual(hold["hold_detail"]["slot"], "test")
        self.assertEqual(hold["unverified"], ["test"])
        self.assertTrue(hold["hold_recorded"])
        self.assertEqual(hold["storage"], "unverified_saved")
        report = self.step("status", "reconcile_first")
        self.assertEqual(report["stage_holds"][self.rid]["reason"], "effort_unobserved")
        self.assertTrue(report["stage"])
        with self.assertRaisesRegex(Hold, "stage_blocked"):
            self.action("build")
        with self.assertRaisesRegex(Hold, "stage_blocked"):
            self.action("assign", slot="reviewer")
        with self.assertRaisesRegex(Hold, "task_changed"):
            self.action("archive", slot="implementation", task="other", files=test_stage.IMPL, evidence=AGENT)
        self.submit("implementation", op="archive")
        with self.assertRaisesRegex(Hold, "archive_not_allowed"):
            self.submit("implementation", op="archive")
        recovered = stage.held_files(self.root, self.tp, self.rid)
        self.assertFalse(recovered["execution_authorized"])
        self.assertEqual(recovered["files"], dict(test=test_stage.TEST, implementation=test_stage.IMPL))
        self.assertNotIn("def twice", str(self.action("status")))
        self.assertIsNone(self.action("status")["target"])
        with self.assertRaises(Hold):
            stage.partner_command(self.root, self.tp, "stage-collect", self.rid)

    def test_no_retention_without_consent(self):
        self.begin(strict=True, keep=False)
        self.assertEqual(self.submit("implementation")["unverified"], [])
        with self.assertRaises(Hold):
            stage.held_files(self.root, self.tp, self.rid)
        with self.assertRaises(Hold):
            self.submit("test", op="archive")

    def test_tool_use_stops_and_is_reported(self):
        self.begin()
        hold = self.submit("test", dict(AGENT, tool_uses=1))
        self.assertEqual(hold["hold"], "tool_used")
        self.assertEqual(hold["roles"]["test"]["observed"]["tool_uses"], 1)
        self.assertEqual(hold["archive_allowed"], [])
        self.assertEqual(hold["unverified"], [])

    def test_typed_hold_and_stop(self):
        self.begin()
        with self.assertRaises(Hold):
            self.action("block", reason="secret", slot="test", phase="submit")
        self.action("block", reason="effort_unobserved", slot="test", phase="submit")
        self.assertEqual(self.action("status")["hold_detail"]["slot"], "test")
        stage.partner_command(self.root, self.tp, "stage-stop", self.rid)
        with self.assertRaisesRegex(Hold, "archive_not_allowed"):
            self.submit("test", op="archive")

    def test_multiple_reasons_forbid_archive(self):
        self.begin(strict=True)
        held = self.submit("test", dict(AGENT, tool_uses=1))
        self.assertEqual(held["hold_detail"]["reasons"], ["effort_unobserved", "tool_used"])
        self.assertEqual(held["archive_allowed"], [])
        self.assertEqual(held["unverified"], [])

    def test_no_policy_downgrade(self):
        self.connect()
        self.scope["evidence"] = dict(POLICY, effort="observed")
        strict = self.proposal()
        self.scope["evidence"]["effort"] = "requested"
        with self.assertRaisesRegex(Hold, "decision_mismatch"):
            self.issue(strict)
        with self.assertRaisesRegex(Hold, "usage_unverified"):
            self.issue(normal=False)


@unittest.skipUnless(os.environ.get("THINKRELAY_TEST_BWRAP") == "1", "requires isolated Linux namespaces")
class Boundary(Base):
    def test_real_isolation_synthetic_observations(self):
        self.complete()
