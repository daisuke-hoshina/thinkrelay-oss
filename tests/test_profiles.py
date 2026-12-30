"""Selection uses trusted policy and adapter capabilities, never a message payload."""

import unittest
from copy import deepcopy

from thinkrelay.profiles import observe_profile, select_profile
from thinkrelay.validation import Hold


def profile(vendor, model, effort):
    return dict(vendor=vendor, model=model, effort=effort)


def offered(item, **changes):
    values = dict(item, selectable=True, observable=True, additional_cost=0)
    values.update(changes)
    return values


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.standard = profile("lab-a", "demo/basic", "medium")
        self.deep = profile("lab-a", "demo/advanced", "high")
        self.other = profile("lab-b", "eval:v1", "xhigh")
        self.rule = dict(requested=self.deep, alternatives=[], reason="check concurrency",
                         require_observation=True)
        self.policy = {
            "roles": {"spoke": dict(self.rule, requested=self.standard),
                      "reviewer": dict(self.rule, requested=self.other)},
            "tasks": {"build": self.rule},
        }
        self.available = [offered(p) for p in (self.standard, self.deep, self.other)]

    def select(self, task_id="build", role="spoke"):
        return select_profile(self.policy, self.available, role=role, task_id=task_id)

    def test_task_policy_does_not_change_reviewer_or_other_tasks(self):
        self.assertEqual(self.select()["selected"], self.deep)
        self.assertEqual(self.select()["source"], "task")
        self.assertEqual(self.select("format")["selected"], self.standard)
        self.assertEqual(self.select(role="reviewer")["selected"], self.other)
        self.assertEqual(self.select(role="reviewer")["source"], "role")
        self.rule["role"] = "reviewer"
        self.assertEqual(self.select(role="reviewer")["selected"], self.deep)
        self.assertEqual(self.select()["selected"], self.standard)

    def test_missing_or_unselectable_profile_never_inherits_another_model(self):
        for entries in ([], [offered(self.deep, selectable=False)],
                        [offered(self.deep, selectable=None)], [offered(self.deep, selectable=1)],
                        [offered(dict(self.deep, effort="medium"))]):
            self.available = [offered(self.standard), *entries]
            with self.subTest(entries=entries), self.assertRaises(Hold) as caught:
                self.select()
            decision = caught.exception.profile
            self.assertEqual(decision["requested"], self.deep)
            self.assertIsNone(decision["selected"])
            self.assertIsNone(decision["additional_cost"])

    def test_alternatives_must_be_authorized_and_safe_in_order(self):
        self.rule["alternatives"] = [self.standard, self.other]
        self.available = [offered(self.other), offered(self.standard, additional_cost=10),
                          offered(self.deep, selectable=False)]
        selection = self.select()
        self.assertEqual(selection["selected"], self.other)
        self.assertEqual(selection["requested"], self.deep)
        self.assertEqual(selection["selection_reason"], "not_selectable")
        self.assertEqual(selection["reason"], self.rule["reason"])
        self.available[1]["additional_cost"] = 0
        self.assertEqual(self.select()["selected"], self.standard)
        self.assertEqual(observe_profile(selection, self.other)["observation_status"], "matched")
        self.assertEqual(observe_profile(selection, self.deep)["observation_status"], "mismatch")

    def test_cost_must_be_explicit_integer_zero(self):
        for amount in (None, False, 0.0, "0", -1, 1):
            self.available = [offered(self.deep, additional_cost=amount)]
            with self.subTest(amount=amount), self.assertRaises(Hold) as caught:
                self.select()
            self.assertEqual(caught.exception.args[0], "cost_unverified")

    def test_required_observation_differs_from_optional_unknown(self):
        self.available = [offered(self.deep, observable=False)]
        with self.assertRaises(Hold):
            self.select()
        self.rule["require_observation"] = False
        decision = self.select()
        evidence = observe_profile(decision, {"effort": "high", "extra": "ignored"})
        self.assertEqual(evidence["observed"], profile("unknown", "unknown", "high"))
        self.assertEqual(evidence["observation_status"], "unknown")
        self.assertEqual(observe_profile(decision, {"effort": "medium"})["observation_status"],
                         "mismatch")

    def test_evidence_is_not_invented_and_does_not_retain_raw_data(self):
        selection = self.select()
        for value in (None, [], {"model": None}, {"effort": "unknown"}, {"model": "bad\nvalue"}):
            evidence = observe_profile(selection, value)
            self.assertEqual(evidence["observation_status"], "unverified")
            self.assertEqual(set(evidence["observed"].values()), {"unknown"})
        self.assertEqual(observe_profile(selection, self.deep)["observation_status"], "matched")
        self.assertEqual(observe_profile(selection, dict(self.deep, vendor="other"))[
            "observation_status"], "mismatch")

    def test_incomplete_overrides_and_ambiguous_capabilities_hold(self):
        with self.assertRaises(Hold):
            self.select(role="hub")
        self.available.append(offered(self.deep, selectable=False))
        with self.assertRaises(Hold):
            self.select()
        self.available.pop()
        for invalid in (None, {}, dict(self.rule, reason=" "), dict(self.rule, alternatives=True),
                        dict(self.rule, require_observation=1), dict(self.rule, unexpected=1),
                        dict(self.rule, requested=dict(self.deep, effort="unknown"))):
            self.policy["tasks"]["build"] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(Hold):
                self.select()

    def test_record_is_independent_of_mutable_inputs(self):
        original = deepcopy(self.deep)
        decision = self.select()
        self.deep["model"] = "replacement"
        self.assertEqual(decision["requested"], original)
        self.assertEqual(decision["selected"], original)
        decision["selected"]["effort"] = "low"
        self.assertEqual(decision["requested"], original)
