"""Exercise the adapter boundary independently of any vendor client."""

from copy import deepcopy
import itertools
import json
from pathlib import Path
import unittest

from thinkrelay.observation import observation_scope
from thinkrelay.profiles import confirm_observation
from thinkrelay.validation import Hold


PROFILE = dict(vendor="demo", model="local/model", effort="high")


def sample(source, at_ns):
    return dict(PROFILE, run_id="run", source=source, at_ns=at_ns)


def confirm(records, minimum="request"):
    return confirm_observation(PROFILE, run_id="run", begin_ns=2, end_ns=4,
                               records=records, minimum=minimum)


class ObservationTests(unittest.TestCase):
    def test_independent_fixtures(self):
        cases = json.loads(Path(__file__).with_name("observation_cases.json").read_bytes())
        self.assertEqual(len(cases), 18)
        for index, (run, begin, end, records, expected) in enumerate(cases):
            with self.subTest(case=index):
                original = deepcopy(records)
                self.assertEqual(observation_scope(run, begin, end, records), expected)
                self.assertEqual(original, records)

    def test_all_short_sequences(self):
        sources = ("api_request", "thread/start", "thread/read", "other")
        choices = list(itertools.product(sources, range(1, 6)))
        valid = {(("api_request", t),): "request" for t in (2, 3, 4)}
        for a, b in itertools.product((1, 2), (4, 5)):
            valid[(("thread/start", a), ("thread/read", b))] = "thread"
        for n in range(4):
            for seq in itertools.product(choices, repeat=n):
                rows = [sample(*entry) for entry in seq]
                self.assertEqual(observation_scope("run", 2, 4, rows),
                                 valid.get(seq, "unverified"), seq)

    def test_malformed_evidence(self):
        record = sample("api_request", 3)
        replaced = dict(record, wrong=record["effort"])
        del replaced["effort"]
        for rows in (None, {}, "bad", [None], [[]], [replaced], [dict(record, at_ns=0)],
                     [dict(record, at_ns=3.0)], [dict(record, effort="unknown")],
                     [dict(record, model=[])], [dict(record, run_id="previous")]):
            with self.subTest(rows=rows), self.assertRaises(Hold):
                confirm(rows)

    def test_thread_is_not_request_evidence(self):
        rows = [sample("thread/start", 1), sample("thread/read", 5)]
        result = confirm(rows, "thread")
        self.assertEqual(result["scope"], "thread")
        self.assertEqual(result["observed"], PROFILE)
        self.assertEqual(result["samples"], [{"source": "thread/start", "at_ns": 1},
                                             {"source": "thread/read", "at_ns": 5}])
        with self.assertRaisesRegex(Hold, "insufficient_observation_scope"):
            confirm(rows)
        for key in PROFILE:
            altered = [rows[0], dict(rows[1], **{key: "different"})]
            with self.subTest(key=key), self.assertRaises(Hold):
                confirm(altered, "thread")

    def test_profile_match_and_minimum_are_both_required(self):
        rows = [sample("api_request", 4)]
        for minimum in ("thread", "request"):
            result = confirm(rows, minimum)
            self.assertEqual(result["scope"], "request")
            self.assertEqual(result["minimum"], minimum)
            self.assertEqual(result["observation_status"], "matched")
            self.assertEqual(result["observed"], PROFILE)
        for minimum in (None, "", "unknown", True):
            with self.assertRaises(Hold):
                confirm(rows, minimum)
        for key in PROFILE:
            with self.assertRaisesRegex(Hold, "unconfirmed_profile"):
                confirm([dict(rows[0], **{key: "different"})])
