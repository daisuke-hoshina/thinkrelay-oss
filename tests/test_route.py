"""M05 の選択結果を合成の履歴と既存の委任用 API で照合する。"""

from copy import deepcopy
from itertools import count, product
import json
import unittest

from thinkrelay.profiles import observe_profile, select_profile
from thinkrelay.routing import select_route
from thinkrelay.validation import Refusal


BASE = dict(vendor="A", model="family/m:1", effort="normal")
HIGH = dict(BASE, effort="high")
OTHER = dict(vendor="B", model="n", effort="high")
ALIAS = dict(BASE, vendor="B")
SIBLING = dict(BASE, model="n")
TASK = dict(task_id="build", role="spoke", kind="code", difficulty=2, risk=1)
REVIEW = dict(TASK, task_id="review", role="reviewer", session="review-session")


def rule(first, *alternatives, required=False, reason="initial policy"):
    return dict(requested=first, alternatives=list(alternatives),
                require_observation=required, reason=reason)


def available(profile, **changes):
    return dict(profile, selectable=True, observable=True, additional_cost=0) | changes


def developer(observed=BASE, session="author"):
    return dict(session=session, observed=observed)


class RouteCase(unittest.TestCase):
    def setUp(self):
        self.sequence = count()
        self.policy = dict(roles=dict(spoke=rule(BASE, HIGH, OTHER)), tasks={})
        self.capabilities = list(map(available, [BASE, HIGH, OTHER]))
        self.levels = [dict(p, tier=2) for p in (BASE, HIGH, OTHER)]

    def sample(self, profile, **changes):
        return dict(run_id=f"private-history-{next(self.sequence)}", role="spoke",
                    kind="code", difficulty=2, risk=1, profile=profile, passed=True,
                    missed=False, cost=5, elapsed_ms=50) | changes

    def pair(self, profile, **changes):
        return [self.sample(profile, **changes) for _ in range(2)]

    def route(self, **changes):
        params = dict(policy=self.policy, capabilities=self.capabilities,
                      task=TASK, levels=self.levels, history=[]) | changes
        # 保留時にも、呼び出し元に渡された設定や実績を並べ替えたり変更したりしない。
        params = deepcopy(params)
        before = deepcopy(params)
        try:
            return select_route(params["policy"], params["capabilities"],
                                **{k: v for k, v in params.items() if k not in ("policy", "capabilities")})
        finally:
            self.assertEqual(params, before)

    def refuse(self, **changes):
        with self.assertRaises(Refusal):
            self.route(**changes)

    def expect(self, selected, *, requested=BASE, tier=2, samples=0, ignored=0,
               required=False, reason="initial policy", **changes):
        route = self.route(**changes)
        self.assertEqual(json.loads(json.dumps(route, allow_nan=False)), route)
        mode = changes.get("mode", "adaptive")
        task = changes.get("task", TASK)
        self.assertEqual(route["mode"], mode)
        self.assertEqual(route["policy_reason"], reason)
        self.assertEqual(route["requested"], requested)
        self.assertEqual(route["selected"], selected)
        for field, value in dict(tier=tier, samples=samples, ignored=ignored).items():
            self.assertIs(type(route[field]), int)
            self.assertEqual(route[field], value, field)
        explanation = route["reason"]
        self.assertIn(mode, explanation)
        self.assertNotIn("private-history-", explanation)
        exact = dict(rule(selected, required=required, reason=explanation), role=task["role"])
        self.assertEqual(route["rule"], exact)
        pinned = dict(roles={}, tasks={task["task_id"]: route["rule"]})
        check = select_profile(pinned, changes.get("capabilities", self.capabilities),
                               role=task["role"], task_id=task["task_id"])
        self.assertEqual(check["selected"], selected)
        self.assertIs(check["require_observation"], required)
        self.assertEqual(check["source"], "task")
        return route


class ModeTests(RouteCase):
    def test_three_modes_on_the_same_task_and_history(self):
        history = self.pair(BASE, cost=9) + self.pair(HIGH) + self.pair(OTHER, cost=0)
        for mode, winner in (("fixed", BASE), ("effort", HIGH), ("adaptive", OTHER)):
            with self.subTest(mode=mode):
                self.expect(winner, history=history, mode=mode, samples=2)
        self.assertEqual(self.route(history=history), self.route(history=history, mode="adaptive"))

    def test_effort_never_changes_vendor_or_model(self):
        self.policy["roles"]["spoke"] = rule(BASE, ALIAS, SIBLING, HIGH)
        self.levels.extend(dict(p, tier=2) for p in (ALIAS, SIBLING))
        self.capabilities.extend(map(available, (ALIAS, SIBLING)))
        self.capabilities[0]["selectable"] = False
        history = self.pair(ALIAS) + self.pair(SIBLING)
        self.expect(HIGH, history=history, mode="effort")
        self.capabilities[1]["selectable"] = False
        self.refuse(history=history, mode="effort")
        self.expect(ALIAS, history=history, samples=2)

    def test_difficulty_and_risk_both_set_the_minimum(self):
        self.levels[0]["tier"] = 1
        self.levels[2]["tier"] = 3
        for difficulty, risk in product((1, 2, 3), repeat=2):
            with self.subTest(difficulty=difficulty, risk=risk):
                task = dict(TASK, difficulty=difficulty, risk=risk)
                tier = max(difficulty, risk)
                self.expect((BASE, HIGH, OTHER)[tier - 1], task=task, tier=tier)
                if tier == 3:
                    self.refuse(task=task, mode="effort")
                self.expect(BASE, task=task, tier=1, mode="fixed")

    def test_one_severe_miss_disqualifies_even_a_first_pass(self):
        history = [self.sample(BASE, missed=True)]
        self.expect(BASE, history=history, mode="fixed", samples=1)
        for mode in ("effort", "adaptive"):
            self.expect(HIGH, history=history, mode=mode)
            self.refuse(history=history + [self.sample(HIGH, missed=True),
                                           self.sample(OTHER, missed=True)], mode=mode)

    def test_first_pass_threshold_and_sample_count(self):
        for passed, total, selected in ((0, 1, BASE), (1, 2, HIGH), (2, 3, HIGH),
                                        (3, 4, BASE), (4, 5, BASE), (5, 7, HIGH)):
            with self.subTest(passed=passed, total=total):
                history = [self.sample(BASE, passed=i < passed) for i in range(total)]
                self.expect(selected, samples=total if selected == BASE else 0, history=history)
                self.expect(BASE, samples=total, history=history, mode="fixed")

    def test_observed_support_precedes_lower_unsupported_tier(self):
        self.levels[1]["tier"] = 3
        history = [self.sample(BASE), self.sample(HIGH)]
        self.expect(BASE, history=history, samples=1)
        self.expect(HIGH, history=history + [self.sample(HIGH)], tier=3, samples=2)

    def test_with_support_lower_tier_precedes_better_statistics(self):
        self.levels[0]["tier"] = 3
        history = self.pair(BASE, cost=0) + self.pair(HIGH) + [
            self.sample(HIGH), self.sample(HIGH, passed=False)]
        self.expect(HIGH, history=history, samples=4)

    def test_cold_start_uses_tier_and_policy_not_a_single_success(self):
        self.levels[0]["tier"] = 3
        self.expect(HIGH, history=[self.sample(OTHER, cost=0)])
        self.policy["roles"]["spoke"] = rule(BASE, OTHER, HIGH)
        self.expect(OTHER, history=[self.sample(HIGH, cost=0)])

    def test_out_of_scope_observations_neither_help_nor_harm(self):
        history = self.pair(HIGH) + self.pair(ALIAS, cost=0)
        for changes in (dict(role="reviewer"), dict(kind="other"), dict(difficulty=1), dict(risk=3)):
            history.extend(self.pair(BASE, cost=0, **changes))
            history.append(self.sample(HIGH, missed=True, **changes))
        history.extend([self.sample(None, missed=True), self.sample(None, kind="other")])
        self.expect(HIGH, history=history, samples=2, ignored=2)
        self.expect(HIGH, history=history[::-1], samples=2, ignored=2)


class RankingTests(RouteCase):
    def test_success_fraction_precedes_cost_and_sample_count(self):
        history = self.pair(BASE, cost=0) + [self.sample(BASE, passed=i != 0) for i in range(2)]
        self.expect(HIGH, history=history + self.pair(HIGH, cost=99), samples=2)

    def test_fractional_mean_cost_includes_failures_and_beats_shorter_time(self):
        first = [self.sample(BASE, cost=i, passed=i == 0, elapsed_ms=1) for i in (0, 0, 0, 7)]
        second = [self.sample(HIGH, cost=i, passed=i != 3) for i in (1, 1, 1, 3)]
        self.expect(HIGH, history=first + second, samples=4)

    def test_equal_fraction_and_mean_cost_compare_mean_time_not_sum(self):
        history = self.pair(BASE, elapsed_ms=5) + [self.sample(HIGH, elapsed_ms=i) for i in (3, 5, 6)]
        self.expect(HIGH, history=history, samples=3)

    def test_one_unit_difference_above_float_precision(self):
        for field in ("cost", "elapsed_ms"):
            with self.subTest(field=field):
                n = 2**54
                history = [self.sample(BASE, **{field: i}) for i in (n, n + 1)]
                self.expect(HIGH, history=history + self.pair(HIGH, **{field: n}), samples=2)

    def test_partial_cost_or_time_never_counts_as_zero(self):
        for field in ("cost", "elapsed_ms"):
            with self.subTest(field=field):
                history = [self.sample(BASE, **{field: i}) for i in (0, None)]
                self.expect(HIGH, history=history + self.pair(HIGH), samples=2)

    def test_two_unknown_costs_compare_time_then_policy_order(self):
        first = self.pair(BASE, cost=None)
        self.expect(HIGH, history=first + self.pair(HIGH, cost=None, elapsed_ms=0), samples=2)
        unknown = self.pair(HIGH, cost=None, elapsed_ms=None) + self.pair(BASE, cost=None, elapsed_ms=None)
        self.expect(BASE, history=unknown, samples=2)

    def test_exact_tie_uses_policy_not_capability_order(self):
        history = self.pair(OTHER) + self.pair(HIGH)
        self.expect(HIGH, levels=self.levels[::-1], capabilities=self.capabilities[::-1],
                    history=history, samples=2)
        self.policy["roles"]["spoke"] = rule(BASE, OTHER, HIGH)
        self.expect(OTHER, history=history, samples=2)


class AuthorityTests(RouteCase):
    def test_level_history_and_capability_do_not_grant_permission(self):
        self.levels.append(dict(ALIAS, tier=2))
        self.capabilities.append(available(ALIAS))
        history = self.pair(ALIAS, cost=0)
        self.expect(BASE, history=history)
        self.refuse(history=history, capabilities=[available(ALIAS)])

    def test_task_override_is_complete_and_cannot_fall_back_to_role(self):
        self.policy["tasks"]["build"] = rule(HIGH, OTHER, reason="task override", required=True)
        history = self.pair(BASE, cost=0)
        self.expect(HIGH, requested=HIGH, required=True, reason="task override", history=history)
        self.capabilities[1]["observable"] = False
        self.expect(OTHER, requested=HIGH, required=True, reason="task override", history=history)
        self.refuse(mode="fixed")
        self.refuse(mode="effort")
        self.refuse(capabilities=[available(BASE)])

    def test_other_task_and_other_role_do_not_override(self):
        self.policy["tasks"] = dict(other=rule(HIGH), build=dict(rule(OTHER), role="reviewer"))
        self.expect(BASE)
        self.policy["roles"].clear()
        self.refuse()

    def test_only_exact_zero_and_explicit_selectable_are_usable(self):
        for field, values in (("additional_cost", (None, False, 0.0, -1, 1, "0")),
                              ("selectable", (None, False, 1, "true"))):
            for value in values:
                with self.subTest(field=field, value=value):
                    self.capabilities[0][field] = value
                    self.refuse(mode="fixed")
                    self.expect(HIGH, history=self.pair(BASE))
            self.capabilities[0] = available(BASE)

    def test_missing_requested_capability_and_no_usable_alternative(self):
        self.expect(HIGH, capabilities=self.capabilities[1:])
        self.refuse(capabilities=self.capabilities[1:], mode="fixed")
        self.refuse(capabilities=[])

    def test_observation_is_enforced_even_when_fixed(self):
        self.policy["roles"]["spoke"] = rule(BASE, HIGH, required=True)
        for value in (False, 1, None):
            with self.subTest(observable=value):
                self.capabilities[0]["observable"] = value
                self.refuse(mode="fixed")
                self.expect(HIGH, required=True)
        self.capabilities[0]["observable"] = False
        self.policy["roles"]["spoke"] = rule(BASE, HIGH)
        self.expect(BASE, mode="fixed")

    def test_exact_rule_rechecked_when_capabilities_change(self):
        self.policy["roles"]["spoke"] = rule(BASE, HIGH, OTHER, required=True)
        route = self.expect(HIGH, history=self.pair(HIGH), required=True, samples=2)
        pinned = dict(roles={}, tasks=dict(build=route["rule"]))
        for change in (dict(additional_cost=1), dict(selectable=False), dict(observable=False)):
            with self.subTest(change=change), self.assertRaises(Refusal):
                caps = [available(BASE), available(HIGH, **change), available(OTHER)]
                select_profile(pinned, caps, role="spoke", task_id="build")
        with self.assertRaises(Refusal):
            select_profile(pinned, self.capabilities, role="spoke", task_id="other")
        with self.assertRaises(Refusal):
            select_profile(pinned, self.capabilities, role="reviewer", task_id="build")


class ReviewTests(RouteCase):
    def setUp(self):
        super().setUp()
        self.policy["roles"]["reviewer"] = rule(BASE, ALIAS, SIBLING, OTHER)
        self.capabilities.extend(map(available, (ALIAS, SIBLING)))
        self.levels.extend(dict(p, tier=2) for p in (ALIAS, SIBLING))
        self.review = dict(task=REVIEW, implementers=[developer()])

    def test_different_session_is_required_for_every_attempt_in_all_modes(self):
        author = dict(vendor="C", model="third", effort="small")
        authors = [developer(author, "early"), developer(author, "review-session"), developer(author)]
        for mode, separation in product(("fixed", "adaptive", "effort"), ("session", "model", "vendor")):
            with self.subTest(mode=mode, separation=separation):
                self.refuse(task=REVIEW, implementers=authors, mode=mode, separation=separation)

    def test_session_can_tolerate_unknown_but_stronger_separation_cannot(self):
        authors = [developer(None, "early"), developer()]
        self.expect(BASE, task=REVIEW, implementers=authors)
        for separation in ("model", "vendor"):
            self.refuse(task=REVIEW, implementers=authors, separation=separation)

    def test_model_label_is_compared_across_vendors_and_efforts(self):
        self.expect(SIBLING, separation="model", required=True, **self.review)
        self.refuse(separation="model", mode="fixed", **self.review)
        self.refuse(separation="model", mode="effort", **self.review)
        self.refuse(task=REVIEW, implementers=[developer(HIGH, "first"), developer(OTHER)],
                    separation="model")

    def test_vendor_must_differ_from_all_authors(self):
        self.expect(ALIAS, separation="vendor", required=True, **self.review)
        self.refuse(separation="vendor", mode="fixed", **self.review)
        self.refuse(task=REVIEW, implementers=[developer(OTHER, "first"), developer()],
                    separation="vendor")

    def test_observable_is_forced_and_pin_requires_a_match(self):
        for field, candidate in (("model", SIBLING), ("vendor", ALIAS)):
            with self.subTest(field=field):
                caps = [available(candidate, observable=False), available(OTHER)]
                route = self.expect(OTHER, required=True, separation=field, capabilities=caps, **self.review)
                self.refuse(separation=field, capabilities=caps[:1], **self.review)
                selected = select_profile(dict(roles={}, tasks=dict(review=route["rule"])), caps,
                                          role="reviewer", task_id="review")
                for observed, expected in ((None, "unverified"), (BASE, "mismatch"), (OTHER, "matched")):
                    self.assertEqual(observe_profile(selected, observed)["observation_status"], expected)

    def test_spoke_override_cannot_change_review_rule(self):
        self.policy["tasks"]["review"] = rule(SIBLING)
        self.expect(BASE, **self.review)
        self.policy["tasks"]["review"] = dict(rule(OTHER, reason="review task"), role="reviewer")
        self.expect(OTHER, requested=OTHER, reason="review task", **self.review)
        self.refuse(capabilities=[available(BASE)], **self.review)

    def test_review_history_does_not_use_spoke_outcomes(self):
        history = self.pair(ALIAS, cost=0) + self.pair(OTHER, role="reviewer")
        self.expect(OTHER, history=history, samples=2, **self.review)

    def test_review_requires_valid_sessions_and_implementers(self):
        self.refuse(task=REVIEW)
        for authors in ([], {}, [None], [dict(session="author")], [developer({}, "author")],
                        [developer(session="")], [developer(session=[])],
                        [dict(developer(), extra=True)], [developer(dict(BASE, effort="unknown"))]):
            with self.subTest(authors=authors):
                self.refuse(task=REVIEW, implementers=authors)
        for task in (dict(TASK, role="reviewer", task_id="review"), dict(REVIEW, task_id="other"),
                     dict(REVIEW, session=""), dict(REVIEW, session=None)):
            with self.subTest(task=task):
                self.refuse(task=task, implementers=[developer()])


class InputTests(RouteCase):
    def test_unknown_modes_and_misplaced_separation_requirements(self):
        for value in ("automatic", None, 1, {}, []):
            with self.subTest(value=value):
                self.refuse(mode=value)
                self.refuse(separation=value)
        self.refuse(separation="vendor")
        self.refuse(separation="model")
        self.refuse(implementers=[])
        self.refuse(implementers=[developer()])
        self.refuse(task=dict(TASK, session="spoke-session"))

    def test_incomplete_or_extended_inputs(self):
        for name, valid in (("task", TASK), ("history", self.sample(BASE)),
                            ("levels", self.levels[0]), ("capabilities", self.capabilities[0])):
            for field in [*valid, "extra"]:
                with self.subTest(name=name, field=field):
                    row = dict(valid)
                    if field == "extra":
                        row[field] = 1
                    else:
                        del row[field]
                    data = dict(task=row, history=[row], levels=[row, *self.levels[1:]],
                                capabilities=[row, *self.capabilities[1:]])
                    self.refuse(**{name: data[name]})

    def test_wrong_container_types(self):
        for name in ("policy", "task", "levels", "history", "capabilities"):
            for value in (None, True, "x", {}, [None], [[]]):
                with self.subTest(name=name, value=value):
                    self.refuse(**{name: value})

    def test_role_and_identifiers(self):
        for field, value in (("role", "hub"), ("role", []), ("task_id", ""), ("task_id", {}),
                             ("kind", "../code"), ("kind", [])):
            with self.subTest(field=field, value=value):
                self.refuse(task=dict(TASK, **{field: value}))

    def test_difficulty_risk_tier_are_strict_integers(self):
        for value in (True, 1.0, 0, 4, "2", None, []):
            with self.subTest(value=value):
                for field in ("difficulty", "risk"):
                    self.refuse(task=dict(TASK, **{field: value}))
                    self.refuse(history=[self.sample(BASE, **{field: value})])
                self.refuse(levels=[dict(self.levels[0], tier=value), *self.levels[1:]])

    def test_levels_cover_every_authorized_candidate_once_even_in_fixed_mode(self):
        self.refuse(levels=self.levels[:-1], mode="fixed")
        self.refuse(levels=self.levels + [dict(self.levels[1])])
        self.refuse(levels=self.levels + [dict(self.levels[1], tier=3)])
        self.refuse(capabilities=self.capabilities + [available(OTHER)])
        self.refuse(capabilities=self.capabilities + [available(OTHER, additional_cost=3)])

    def test_invalid_profile_labels_anywhere(self):
        for field, value in (("model", "unknown"), ("vendor", ""), ("effort", []),
                             ("model", "bad label"), ("effort", "x" * 129)):
            with self.subTest(field=field, value=value):
                profile = dict(BASE, **{field: value})
                self.refuse(history=[self.sample(profile)])
                self.refuse(levels=self.levels + [dict(profile, tier=2)])
                self.refuse(capabilities=self.capabilities + [available(profile)])
                self.refuse(policy=dict(roles=dict(spoke=rule(BASE, profile)), tasks={}))

    def test_ambiguous_or_incomplete_policy(self):
        for changes in (dict(reason=" "), dict(reason="bad\nreason"), dict(reason="x" * 257),
                        dict(alternatives={}), dict(alternatives=[HIGH, HIGH]),
                        dict(alternatives=[BASE]), dict(require_observation=1),
                        dict(requested=None), dict(extra="x")):
            with self.subTest(changes=changes):
                self.refuse(policy=dict(roles=dict(spoke=rule(BASE) | changes), tasks={}))
        for override in (["BASE"], dict(requested=BASE), dict(rule(BASE), role=[])):
            self.refuse(policy=dict(self.policy, tasks=dict(build=override)))

    def test_invalid_history_is_not_silently_discarded(self):
        for field, value in (("cost", False), ("cost", -1), ("cost", 1.0),
                             ("elapsed_ms", True), ("elapsed_ms", -1), ("elapsed_ms", "12"),
                             ("passed", 1), ("missed", 0), ("passed", None), ("kind", []),
                             ("role", "hub"), ("role", {}), ("run_id", []), ("run_id", ""),
                             ("profile", {}), ("profile", dict(BASE, extra=True))):
            with self.subTest(field=field, value=value):
                self.refuse(history=[dict(self.sample(OTHER), **{field: value})], mode="fixed")
        self.refuse(history=[self.sample(None, passed=1)])
        self.refuse(history=[self.sample(OTHER, kind="other", cost=-1)])

    def test_run_ids_unique_even_when_history_would_be_ignored(self):
        sample = self.sample(BASE)
        for other in (sample, dict(sample, kind="other"), dict(sample, profile=None)):
            with self.subTest(other=other):
                self.refuse(history=[sample, other])
