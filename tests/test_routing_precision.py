"""履歴順や整数の精度、繰り返した試行、固定先との取り違えを検査する。"""

from copy import deepcopy
import json
import unittest

from thinkrelay.profiles import select_profile
from thinkrelay.routing import select_route
from thinkrelay.validation import Refusal


class RoutingPrecisionTests(unittest.TestCase):
    def setUp(self):
        self.first = dict(vendor="lab", model="code/v1", effort="high")
        self.other = dict(self.first, effort="medium")
        self.rule = dict(requested=self.first, alternatives=[self.other],
                         reason="integrated tests", require_observation=False)
        self.policy = dict(roles=dict(spoke=self.rule, reviewer=self.rule), tasks={})
        choices = [self.first, self.other]
        self.caps = [dict(p, selectable=True, observable=True, additional_cost=0) for p in choices]
        self.params = dict(task=dict(task_id="build", role="spoke", kind="code", difficulty=2, risk=1),
                           levels=[dict(p, tier=2) for p in choices], history=[])

    def observed(self, profile, **updates):
        history = self.params["history"]
        row = dict(run_id=f"run-{len(history)}", role="spoke", kind="code", difficulty=2, risk=1,
                   profile=profile, passed=True, missed=False, cost=2**62, elapsed_ms=2**62)
        history.append(row | updates)

    def choose(self, **updates):
        return select_route(self.policy, self.caps, **(self.params | updates))

    def test_mean_cost_then_elapsed_time_are_exact_for_different_sample_counts(self):
        for profile in (self.first, self.other, self.other, self.first, self.other):
            self.observed(profile)
        row = self.params["history"][0]
        row["cost"] += 1
        row["elapsed_ms"] -= 1
        self.assertEqual(self.choose()["selected"], self.other)
        row["cost"] -= 1
        self.assertEqual(self.choose()["selected"], self.first)
        row["elapsed_ms"] += 2
        self.assertEqual(self.choose()["selected"], self.other)
        row["elapsed_ms"] -= 1
        self.assertEqual(self.choose()["selected"], self.first)

    def test_incomplete_cost_is_not_zero_or_an_average_of_partial_measurements(self):
        for amount in (0, None):
            self.observed(self.first, cost=amount, elapsed_ms=1)
            self.observed(self.other)
        self.observed(None, missed=True)
        self.observed(self.other, missed=True, risk=3)
        result = self.choose()
        self.assertEqual(result["selected"], self.other)
        self.assertIsNone(result["candidates"][0]["cost"])
        self.assertEqual((result["samples"], result["ignored"]), (2, 1))
        self.params["history"].reverse()
        self.assertEqual(self.choose(), result)
        self.assertNotIn("run-", json.dumps(result))

    def test_measurement_limits_apply_per_run_and_totals_keep_full_precision(self):
        high = 2**63 - 1
        for amount in (0, high, high):
            self.observed(self.first, cost=amount, elapsed_ms=amount)
        route = json.loads(json.dumps(self.choose()))
        for field in ("cost", "elapsed_ms"):
            self.assertEqual(route["candidates"][0][field], high * 2)
            for invalid in (-1, high + 1, 10**4300, False, 0.0):
                with self.subTest(field=field), self.assertRaises(Refusal):
                    self.choose(history=[dict(self.params["history"][0], **{field: invalid})])

    def test_rule_stays_pinned_even_when_preferred_choice_becomes_available(self):
        self.caps[0]["selectable"] = False
        original = deepcopy((self.policy, self.caps, self.params))
        route = self.choose(mode="effort")
        self.assertEqual(original, (self.policy, self.caps, self.params))
        self.caps[0]["selectable"] = True
        route["selected"]["model"] = "changed"
        route["candidates"][1]["profile"]["model"] = "changed"
        policy = dict(roles=self.policy["roles"], tasks={"build": route["rule"]})
        params = dict(role="spoke", task_id="build")
        self.assertEqual(select_profile(policy, self.caps, **params)["selected"], self.other)
        with self.assertRaises(Refusal):
            select_profile(policy, self.caps[:1], **params)

    def test_repeated_session_checks_every_attempt_and_forces_observation(self):
        task = dict(self.params["task"], task_id="review", role="reviewer", session="reviewer")
        attempts = [dict(session="worker", observed=dict(self.first, model="alt", vendor="other")),
                    dict(session="worker", observed=dict(self.first, vendor="other"))]
        with self.assertRaises(Refusal):
            self.choose(task=task, separation="model", implementers=attempts)
        route = self.choose(task=task, separation="vendor", implementers=attempts)
        self.assertTrue(route["rule"]["require_observation"])
        attempts[-1]["session"] = task["session"]
        with self.assertRaises(Refusal):
            self.choose(task=task, implementers=attempts)
