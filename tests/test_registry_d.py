"""A project registration can change while two local Hub connections coexist."""

import unittest
from copy import deepcopy
from pathlib import Path

import test_review
from test_parallel import capability, rule
from test_review import REVIEWER
from thinkrelay.validation import Refusal


class RegistryHandover(unittest.TestCase):
    def setUp(self):
        self.flow = test_review.ReviewTests()
        self.addCleanup(self.flow.doCleanups)
        self.flow.setUp()

    def update(self, field):
        case = self.flow.case
        case.registry = deepcopy(case.registry)
        project = case.registry["projects"]["A"]
        if field == "implementers":
            project["task"]["implementers"].append("A-r")
        elif field == "inbox":
            inbox = Path(project["root"]) / "new-inbox"
            inbox.mkdir(mode=0o700)
            project["inbox"] = str(inbox)
        elif field == "policy":
            project["parallel"]["policy"]["roles"]["reviewer"] = rule(REVIEWER)
        elif field == "cost":
            project["parallel"]["capabilities"]["r"] = [
                dict(capability(REVIEWER), additional_cost=1)
            ]
        current = case.open()
        current.review_history("job")
        return current

    def check_assignment(self, field):
        self.flow.prepare()
        current = self.update(field)
        with self.assertRaises(Refusal):
            self.flow.pin()
        self.flow.ledger = current
        with self.assertRaises(Refusal):
            self.flow.pin()
        self.assertFalse(current.review_history("job"))

    def test_current_implementers_apply_to_both_connections(self):
        self.check_assignment("implementers")

    def test_changed_review_destination(self):
        self.check_assignment("inbox")

    def test_changed_review_policy(self):
        self.check_assignment("policy")

    def test_changed_reviewer_cost(self):
        self.check_assignment("cost")

    def test_pending_review_is_retired_when_reviewer_joins_implementation(self):
        self.flow.prepare()
        key = self.flow.pin()
        current = self.update("implementers")
        with self.assertRaises(Refusal):
            self.flow.deliver(key)
        self.assertEqual(current.review_history("job")[0]["state"], "invalidated")

    def test_restoring_previous_registration_does_not_restore_pass(self):
        key = self.flow.complete()
        current = self.update("implementers")
        with self.assertRaises(Refusal):
            self.flow.check(key)
        # The current Hub restores the previous list without a status query.
        current.project["task"]["implementers"].remove("A-r")
        self.flow.ledger = current
        self.assertEqual(current.review_history("job")[0]["state"], "invalidated")
        self.assertFalse(self.flow.reports())
        with self.assertRaises(Refusal):
            self.flow.check(key)

    def test_unchanged_registration_allows_two_readers(self):
        key = self.flow.complete()
        self.flow.case.registry = deepcopy(self.flow.case.registry)
        self.assertTrue(self.flow.case.open().status("job")["complete"])
        self.assertTrue(self.flow.check(key)["matched"])
