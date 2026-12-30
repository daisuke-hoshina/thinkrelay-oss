"""The standard sender drops identifiers before the evaluator sees a trace."""

import io
import json
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from unittest.mock import patch

from thinkrelay.cli import main
from thinkrelay.evaluation import project
from thinkrelay.shadow import evaluate
from thinkrelay.validation import Hold


def sample():
    task = dict(task_id="internal-task", request_id="private", state="verified",
                review_ref="fix", evidence_ref="internal-evidence", artifact_ref="internal-result",
                result_id="r", tests_ref="suite", target_sha="a" * 40,
                profile=dict(require_observation=False, observation_status="unknown", secret="private-raw-text"))
    summary = dict(request_id="private", tasks=[task], review_id="fix", review_state="pass",
                   hold_reason=None, withdrawn=False, complete=True, uncollected=[], session="private")
    review = dict(request_id="private", review_id="fix", state="pass",
                  snapshot=dict(evidence_ref="suite", base_sha="b" * 40, target_sha="c" * 40))
    return summary, review


def shadow(raw, *args):
    output = io.StringIO()
    with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(raw))), redirect_stdout(output):
        code = main(["shadow", *args])
    return code, json.loads(output.getvalue())


class ProjectCases(unittest.TestCase):
    def test_link_to_latest_review_not_initial_submission(self):
        state, review = sample()
        before = deepcopy((state, review))
        frame = project(state, sequence=1, review=review)
        self.assertEqual((state, review), before)
        self.assertTrue(frame["tasks"][0]["bound"])
        data = dict(schema_version=1, frames=[frame])
        self.assertTrue(evaluate(data)["frames"][0]["complete"])
        self.assertEqual(evaluate(data, strict=True)["frames"][0]["reasons"], ["observation_unconfirmed"])
        for word in ("private", "internal", "private-raw-text", "suite", "fix", "a" * 40):
            self.assertNotIn(word, json.dumps(data))

    def test_stale_evidence(self):
        for key in ("review_ref", "tests_ref"):
            state, review = sample()
            state["tasks"][0][key] = "old"
            frame = project(state, sequence=1, review=review)
            self.assertFalse(frame["tasks"][0]["bound"])
            result = evaluate(dict(schema_version=1, frames=[frame]))
            self.assertEqual(result["differences"], 1)
            self.assertEqual(result["frames"][0]["reasons"], ["review_unbound"])

    def test_reject_mixed_snapshot(self):
        state, review = sample()
        for wrong in (None, {}, dict(review, request_id="other"), dict(review, state="reject"),
                      dict(review, review_id="old"), dict(review, snapshot={}), dict(review, snapshot=None)):
            with self.assertRaises(Hold):
                project(state, sequence=1, review=wrong)
        for task in (None, {}, dict(state["tasks"][0], request_id="other"),
                     dict(state["tasks"][0], profile=None),
                     dict(state["tasks"][0], profile=dict(observation_status="matched"))):
            with self.assertRaises(Hold):
                project(dict(state, tasks=[task]), sequence=1, review=review)
        for bad in (dict(state, uncollected=["other"]), dict(state, tasks=state["tasks"] * 2),
                    dict(state, hold_reason=False), dict(state, complete=1)):
            with self.assertRaises(Hold):
                project(bad, sequence=1, review=review)

    def test_observed_and_waiting(self):
        state, review = sample()
        model = dict(vendor="private", model="private", effort="private")
        task = state["tasks"][0]
        task["profile"].update(selected=model, observed=model, observation_status="matched")
        frame = project(state, sequence=1, review=review)
        self.assertNotIn("private", json.dumps(frame))
        self.assertEqual(evaluate(dict(schema_version=1, frames=[frame]), strict=True)["differences"], 0)
        task["profile"]["observed"] = dict(model, model="different")
        with self.assertRaises(Hold):
            project(state, sequence=1, review=review)
        del state["review_id"], state["review_state"]
        state.update(complete=False, uncollected=["internal-task"])
        task.update(profile=None, state="created", review_ref=None, artifact_ref=None,
                    result_id=None, evidence_ref=None, tests_ref=None)
        frame = project(state, sequence=1)
        self.assertEqual(frame["reference"], dict(complete=False, uncollected=1))
        self.assertEqual(frame["review"], "none")

    def test_shadow_stdin_only(self):
        state, review = sample()
        raw = json.dumps(dict(schema_version=1, frames=[project(state, sequence=1, review=review)])).encode()
        self.assertEqual(shadow(raw)[1]["differences"], 0)
        self.assertEqual(shadow(raw, "--strict")[1]["differences"], 1)
        self.assertEqual(shadow(raw, "--strict", "--strict")[0], 2)
        self.assertEqual(shadow(raw, "--config", "some-file")[0], 2)
        for invalid in (b"", b'{"a":1,"a":2}', b"\xff", raw + b" " * (4 * 1024**2),
                        raw.replace(b"verified", b"private-data"), b'{"private":"never-return"}'):
            code, result = shadow(invalid)
            self.assertEqual(code, 2)
            self.assertNotIn("private", json.dumps(result))
            self.assertNotIn("frames", result)
