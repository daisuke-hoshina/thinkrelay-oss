"""Two synthetic Spokes, independent work directories, and an isolated ledger."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import monotonic_ns

from test_ledger import REVISIONS, SAFETY, project, source
from thinkrelay import Ledger
from thinkrelay.validation import Refusal


CODE = dict(vendor="alpha", model="code", effort="high")
TEST = dict(vendor="beta", model="test", effort="medium")
OWNERS = {"aggregate": "s1", "tests": "s2"}


def rule(profile):
    return dict(requested=profile.copy(), reason="task requirements",
                alternatives=[], require_observation=True)


def capability(profile):
    return dict(**profile, selectable=True, observable=True, additional_cost=0)


def tasks(status):
    return {task["task_id"]: task for task in status["tasks"]}


class ParallelTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        config = project(self.root)
        self.members = config["members"]
        spoke = self.members.pop("s")
        for generation, (task, member) in enumerate(OWNERS.items(), start=2):
            scope = f"work/{task}"
            (self.root / scope).mkdir(mode=0o700, parents=True)
            self.members[member] = dict(spoke, session=f"A-{member}", generation=generation,
                                        grants=dict(spoke["grants"], edit=scope))
        config["task"].update(owner="s1", implementers=["A-s1", "A-s2"])
        self.capabilities = {"s1": [capability(CODE)], "s2": [capability(TEST)]}
        self.policy = dict(roles={"spoke": rule(TEST)}, tasks={"aggregate": rule(CODE)})
        config["parallel"] = dict(owners=OWNERS.copy(), policy=self.policy,
                                  capabilities=self.capabilities)
        self.registry = dict(schema_version=1, projects={"A": config})
        self.calls = []
        self.workers = {member: self.worker(member) for member in OWNERS.values()}

    def open(self, create=False):
        return Ledger(self.registry, source("h"), create=create,
                      clock=lambda: datetime(2026, 1, 1, tzinfo=UTC))

    def assign(self):
        self.ledger = self.open(create=True)
        common = dict(schema_version=1, project_id="A", request_id="job",
                      sent_at="2026-01-01T00:00:00Z")
        refs = dict(spec_ref="spec", policy_ref="policy", deadline="2026-01-01T01:00:00Z")
        payload = dict(**refs, scope_ref="work", goal_ref="goal", exclusions_ref="excluded",
                       criteria_ref="checks", task_ids=list(OWNERS), review_required=False)
        self.request = dict(**common, kind="request", message_id="req", sender="p",
                            recipient="h", reply_to=None, payload=payload)
        self.ledger.receive(self.request, source("p"))
        self.dispatches = {}
        for index, (task, member) in enumerate(OWNERS.items(), start=1):
            registration = self.members[member]
            dispatch = dict(**common, kind="dispatch", message_id=f"msg{index}",
                            sender="h", recipient=member, reply_to="req", task_id=task,
                            dispatch_id=f"d{index}", attempt=1,
                            owner_generation=registration["generation"],
                            payload=dict(**refs, scope_ref=registration["grants"]["edit"],
                                         depends_on=[]))
            self.dispatches[member] = dispatch
            self.ledger.receive(dispatch, source("h"))

    def worker(self, member, **changes):
        def perform(dispatch, selected, directory):
            self.calls.append((member, dispatch["dispatch_id"]))
            return dict(state="reported", evidence_ref=f"done-{member}",
                        artifact_ref=f"patch-{member}", target_sha=REVISIONS["target_sha"],
                        observed=selected.copy()) | changes
        return perform

    def run_both(self):
        return self.ledger.run_parallel(["d1", "d2"], self.workers)

    def verify(self, index):
        return self.ledger.verify(f"d{index}", artifact_ref=f"patch-s{index}",
                                  target_sha=REVISIONS["target_sha"], tests_ref="checks")

    def test_overlap_separate_outputs_selection_and_completion(self):
        self.assign()
        barrier = Barrier(2, timeout=10)
        intervals = {}

        def concurrent(member):
            def perform(dispatch, selected, directory):
                start = monotonic_ns()
                barrier.wait()
                expected = self.root / "work" / dispatch["task_id"]
                self.assertEqual(directory, expected)
                (directory / "output").write_text(member, encoding="utf-8")
                intervals[member] = (start, monotonic_ns())
                return self.worker(member)(dispatch, selected, directory)
            return perform

        self.workers = {member: concurrent(member) for member in OWNERS.values()}
        status = self.run_both()
        self.assertFalse(status["complete"])
        self.assertCountEqual(self.calls, [("s1", "d1"), ("s2", "d2")])
        self.assertLess(max(i[0] for i in intervals.values()), min(i[1] for i in intervals.values()))
        persisted = tasks(self.open().status("job"))
        for task, member in OWNERS.items():
            output = self.root / "work" / task / "output"
            self.assertEqual(output.read_text(encoding="utf-8"), member)
            self.assertEqual(persisted[task]["state"], "reported")
            profile = persisted[task]["profile"]
            for key in ("requested", "selected", "observed"):
                self.assertEqual(profile[key], CODE if member == "s1" else TEST)
            self.assertEqual(profile["observation_status"], "matched")
        self.assertFalse(self.verify(1)["complete"])
        self.assertTrue(self.verify(2)["complete"])

    def test_failed_is_distinct_from_uncollected(self):
        self.assign()
        self.workers["s1"] = self.worker("s1", artifact_ref=None)

        def failed(dispatch, selected, directory):
            return dict(state="failed", evidence_ref="failure", observed=selected)

        self.workers["s2"] = failed
        result = tasks(self.run_both())
        self.assertEqual(result["aggregate"]["state"], "reported")
        self.assertIsNone(result["aggregate"]["artifact_ref"])
        self.assertEqual(result["tests"]["state"], "failed")
        for index in (1, 2):
            with self.assertRaises(Refusal):
                self.verify(index)
        self.assertFalse(self.ledger.status("job")["complete"])

    def test_lost_response_does_not_block_independent_work(self):
        self.assign()

        def timeout(dispatch, selected, directory):
            raise TimeoutError

        self.workers["s2"] = timeout
        result = tasks(self.run_both())
        self.assertEqual(result["tests"]["state"], "unknown")
        self.assertEqual(result["aggregate"]["state"], "reported")
        self.assertFalse(self.verify(1)["complete"])

    def test_cost_and_unapproved_model_hold_without_launch(self):
        self.capabilities["s1"][0]["additional_cost"] = 1
        self.capabilities["s2"][0]["model"] = "unapproved"
        self.assign()
        result = tasks(self.run_both())
        self.assertEqual(self.calls, [])
        for task in OWNERS:
            self.assertEqual(result[task]["state"], "held")
            self.assertTrue(result[task]["hold_reason"])
            self.assertIsNone(result[task]["profile"]["selected"])

    def test_authorized_fallback_and_optional_observation_are_recorded(self):
        alternative = dict(CODE, effort="medium")
        self.policy["tasks"]["aggregate"]["alternatives"] = [alternative]
        self.capabilities["s1"] = [dict(capability(CODE), selectable=False),
                                    capability(alternative)]
        self.policy["roles"]["spoke"]["require_observation"] = False
        self.capabilities["s2"][0]["observable"] = False
        self.workers["s2"] = self.worker("s2", observed=None)
        self.assign()
        self.assertEqual(self.run_both()["state"], "reported")
        result = tasks(self.open().status("job"))
        profile = result["aggregate"]["profile"]
        self.assertEqual(profile["requested"], CODE)
        self.assertEqual(profile["selected"], alternative)
        self.assertEqual(profile["observed"], alternative)
        self.assertEqual(profile["selection_reason"], "not_selectable")
        self.assertEqual(result["tests"]["profile"]["observation_status"], "unknown")

    def test_unknown_and_mismatched_observations_block_verification_and_retry(self):
        self.assign()
        self.workers["s1"] = self.worker("s1", observed=None)
        self.workers["s2"] = self.worker("s2", observed=dict(TEST, effort="low"))
        result = tasks(self.run_both())
        for index, (task, observation) in enumerate((("aggregate", "unverified"),
                                                   ("tests", "mismatch")), start=1):
            self.assertEqual(result[task]["state"], "unknown")
            self.assertEqual(result[task]["profile"]["observation_status"], observation)
            with self.assertRaises(Refusal):
                self.verify(index)
            retry = dict(self.dispatches[f"s{index}"], message_id=f"retry{index}",
                         dispatch_id=f"next{index}", attempt=2)
            with self.assertRaises(Refusal):
                self.ledger.retry(retry, **SAFETY)

    def test_legacy_launch_and_invalid_batches_are_blocked(self):
        self.assign()
        with self.assertRaises(Refusal):
            self.ledger.claim("d1", cost=0)
        with self.assertRaises(Refusal):
            self.ledger.start("d2", self.calls.append, cost=0)
        for ids, workers in ((["d1", "d1"], self.workers), (["d1", "absent"], self.workers),
                             (["d1", "d2"], {"s1": self.workers["s1"]})):
            with self.subTest(ids=ids), self.assertRaises(Refusal):
                self.ledger.run_parallel(ids, workers)
        self.assertEqual(self.calls, [])
        self.assertEqual({task["state"] for task in self.ledger.status("job")["tasks"]},
                         {"assigned"})

    def test_withdrawn_is_never_started(self):
        self.assign()
        self.ledger.withdraw("job")
        self.assertTrue(self.run_both()["withdrawn"])
        self.assertEqual(self.calls, [])

    def test_unknown_worker_cannot_be_reused_even_after_withdrawal(self):
        self.assign()
        self.ledger.receive(dict(self.request, request_id="next", message_id="req2"), source("p"))
        for i, dispatch in enumerate(self.dispatches.values(), start=3):
            following = dict(dispatch, request_id="next", reply_to="req2",
                             message_id=f"msg{i}", dispatch_id=f"d{i}")
            self.ledger.receive(following, source("h"))
        with self.assertRaises(Refusal):
            self.ledger.run_parallel(["d1", "d4"], self.workers)
        self.assertEqual(self.calls, [])
        self.workers["s1"] = self.worker("s1", observed=None)
        first = self.ledger.run_parallel(["d1"], self.workers)
        self.assertEqual(tasks(first)["aggregate"]["state"], "unknown")
        self.ledger.withdraw("job")
        self.workers["s1"] = self.worker("s1")
        second = tasks(self.open().run_parallel(["d3", "d4"], self.workers))
        self.assertEqual(second["aggregate"]["hold_reason"], "worker_busy")
        self.assertEqual(second["tests"]["state"], "reported")
        self.assertEqual(self.calls, [("s1", "d1"), ("s2", "d4")])

    def test_overlapping_scopes_are_blocked(self):
        self.members["s1"]["grants"]["edit"] = "work"
        with self.assertRaises(Refusal):
            self.assign()
            self.run_both()
        self.assertEqual(self.calls, [])

    def test_shared_session_is_blocked(self):
        self.members["s2"]["session"] = self.members["s1"]["session"]
        with self.assertRaises(Refusal):
            self.assign()
            self.run_both()
        self.assertEqual(self.calls, [])

    def test_racing_hubs_launch_each_dispatch_only_once(self):
        self.assign()
        barrier = Barrier(2, timeout=10)

        def race():
            ledger = self.open()
            barrier.wait()
            ledger.run_parallel(["d1", "d2"], self.workers)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(race) for _ in range(2)]
            for future in futures:
                future.result()
        self.assertCountEqual(self.calls, [("s1", "d1"), ("s2", "d2")])
        for task in self.ledger.status("job")["tasks"]:
            self.assertEqual(task["state"], "reported")
