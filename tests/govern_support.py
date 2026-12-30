"""M04 の公開 API 用の合成案件。時刻、元依頼、模擬実行先は試験ごとに独立。"""

from contextlib import chdir
from copy import deepcopy
from datetime import UTC, datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_ledger import project, source
from thinkrelay import Ledger
from thinkrelay.governance import Governance
from thinkrelay.validation import Refusal


def job(**changes):
    return dict(project_id="A", request_id="req", task_id="t", target="local", operation="check",
                data_ref="sample", input_ref="v1", case="one", attempt=1, cost=10) | changes


def decision(**changes):
    return dict(project_id="A", request_id="req", task_id="t", decision_id="D1", source_ref="human-1",
                kind="approved", actor="h", target="local", operation="check", data_ref="sample",
                input_ref="v1", cases=["one", "two"], limit=1, budget=10, max_cost=10,
                expires_at="2030-01-01T01:00:00Z", stop_rule="finish_inflight") | changes


def receipt(key, **changes):
    return dict(run_id=key, external_id=f"external-{key}", evidence_ref=f"audit-{key}",
                artifact_ref=f"result-{key}", expected_count=1, actual_count=1,
                checked=True, exit_code=0, cost=10) | changes


class GovernanceCase(unittest.TestCase):
    tasks = ("t",)
    review_required = False

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.stop = self.root / "store" / "STOP"
        self.now = datetime(2030, 1, 1, tzinfo=UTC)
        self.project = project(self.root)
        members = self.project["members"]
        members["h"]["grants"]["execute"] = "store"
        members["p"]["grants"]["approve"] = "inbox"
        members["q"] = dict(deepcopy(members["p"]), session="A-q")
        self.registry = dict(schema_version=1, projects={"A": self.project})
        self.hub = source("h")
        self.partner = source("p")
        self.calls = []
        self.reopen(create=True)
        self.request = dict(
            schema_version=1, project_id="A", request_id="req", kind="request", sender="p",
            recipient="h", message_id="m1", reply_to=None, sent_at="2030-01-01T00:00:00Z",
            payload=dict(scope_ref="src", spec_ref="spec", policy_ref="policy", goal_ref="goal",
                         exclusions_ref="exclude", criteria_ref="criteria", task_ids=list(self.tasks),
                         deadline="2030-01-01T02:00:00Z", review_required=self.review_required))
        self.ledger.receive(self.request, self.partner)

    def connection(self, *, create=False):
        return Ledger(deepcopy(self.registry), self.hub, create=create, clock=lambda: self.now)

    def reopen(self, *, create=False):
        self.ledger = self.connection(create=create)
        self.g = Governance(self.ledger)

    def record(self, **changes):
        return self.g.record(self.partner, decision(**changes))

    def reserve(self, **changes):
        result = self.g.reserve("D1", job(**changes))
        self.assertEqual(result["state"], "reserved")
        self.assertIsInstance(result["run_id"], str)
        return result["run_id"]

    def start(self, **changes):
        self.record(**changes)
        return self.reserve()

    def launch(self, key, requested):
        self.calls.append((key, requested))
        return receipt(key, cost=requested["cost"])

    def lost(self, key, requested):
        self.calls.append((key, requested))
        raise TimeoutError("synthetic timeout")

    def totals(self, *, reserved=0, reserved_cost=0, used=0, spent=0, remaining=None, revoked=False):
        status = self.g.status("D1")
        json.dumps(status, allow_nan=False)
        self.assertEqual(status["decision_id"], "D1")
        self.assertIs(status["revoked"], revoked)
        self.assertIsInstance(status["runs"], list)
        for field, expected in dict(reserved=reserved, reserved_cost=reserved_cost,
                                    used=used, spent=spent, remaining=remaining).items():
            if expected is not None:
                self.assertIs(type(status[field]), int)
                self.assertEqual(status[field], expected, field)
        return status

    def run_state(self, key, expected):
        runs = [r for r in self.g.status("D1")["runs"] if r["run_id"] == key]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["state"], expected)

    def blocked(self, key, *, governance=None):
        previous = len(self.calls)
        with self.assertRaises(Refusal):
            (governance or self.g).execute(key, self.launch)
        self.assertEqual(len(self.calls), previous)
