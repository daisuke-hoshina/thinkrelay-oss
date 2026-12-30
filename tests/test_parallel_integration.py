"""Cross-process claims and policy enforcement using the M02-C demonstration fixture."""

import json
import os
import subprocess
import sys
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

import thinkrelay
from thinkrelay import Ledger
from thinkrelay.profiles import confirm_observation
from thinkrelay.validation import Refusal

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "examples"), *sys.path]):
    from parallel_demo import PROFILES, setup


def race_worker(tag):
    # Both processes use independent connections. Each call leaves a durable,
    # non-idempotent trace in its own assigned output directory.
    registry, hub = json.loads(Path("fixture.json").read_text(encoding="utf-8"))
    ledger = Ledger(registry, hub)
    Path(f"ready-{tag}").touch()
    until = monotonic() + 10
    while not (Path("ready-1").exists() and Path("ready-2").exists()):
        if monotonic() > until:
            raise TimeoutError("second process not ready")
        sleep(0.01)

    def work(dispatch, selected, directory):
        with (directory / "calls").open("a", encoding="utf-8") as f:
            f.write(dispatch["dispatch_id"] + "\n")
        return dict(state="reported", observed=PROFILES[dispatch["recipient"]],
                    artifact_ref="output", evidence_ref="receipt", target_sha="b" * 40)

    try:
        ledger.run_parallel(["d-aggregate", "d-tests"], {"s": work, "t": work})
    except Refusal:
        pass  # The losing Hub must not submit another call.


def interrupted_worker():
    registry, hub = json.loads(Path("fixture.json").read_text(encoding="utf-8"))
    saved = Event()

    def work(dispatch, selected, directory):
        evidence = dict(run_id=dispatch["run_id"], observed=PROFILES["s"])
        with (directory / "receipt").open("x", encoding="utf-8") as f:
            json.dump(evidence, f)
            f.flush()
            os.fsync(f.fileno())
        saved.set()

    def checkpoint(stage):
        if stage == "after_launch" and saved.wait(timeout=5):
            os._exit(74)  # Stop only the disposable child before its commit.

    ledger = Ledger(registry, hub, checkpoint=checkpoint)
    ledger.run_parallel(["d-aggregate"], {"s": work})


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.file = Path(__file__).resolve()
        folder = Path(self.enterContext(TemporaryDirectory())).resolve() / "demo"
        self.registry, self.hub, self.partner, self.request, self.dispatches = setup(folder)
        self.enterContext(chdir(folder / "A"))
        self.config = self.registry["projects"]["A"]["parallel"]
        self.calls = []

    def assigned(self):
        ledger = Ledger(self.registry, self.hub, create=True)
        ledger.receive(self.request, self.partner)
        for dispatch in self.dispatches:
            ledger.receive(dispatch, self.hub)
        return ledger

    def work(self, dispatch, selected, directory):
        self.calls.append(selected.copy())
        return dict(state="reported", observed=PROFILES["t"].copy(),
                    artifact_ref="code", target_sha="b" * 40, evidence_ref="done")

    def test_adapter_checks_scope_before_reporting(self):
        ledger = self.assigned()

        def work(dispatch, selected, directory):
            run = dispatch["run_id"]
            profile = PROFILES[dispatch["recipient"]]
            rows = [dict(profile, run_id=run, source=source, at_ns=t)
                    for source, t in (("thread/start", 1), ("thread/read", 4))]
            minimum = {"aggregate": "request", "tests": "thread"}[dispatch["task_id"]]
            proof = confirm_observation(selected, run_id=run, begin_ns=2, end_ns=3,
                                        records=rows, minimum=minimum)
            return dict(state="reported", observed=proof["observed"], evidence_ref="done",
                        artifact_ref="code", target_sha="b" * 40)

        status = ledger.run_parallel(["d-aggregate", "d-tests"], {"s": work, "t": work})
        self.assertEqual({task["task_id"]: task["state"] for task in status["tasks"]},
                         {"aggregate": "unknown", "tests": "reported"})
        self.assertFalse(status["complete"])
        self.assertFalse(any(m["kind"] == "report" for m in ledger.outbox()))

    def test_two_processes_racing_for_both_assignments(self):
        self.assigned()
        Path("fixture.json").write_text(json.dumps([self.registry, self.hub]), encoding="utf-8")
        package = Path(thinkrelay.__file__).resolve().parents[1]
        workers = [self.enterContext(subprocess.Popen(
            [sys.executable, "-BPS", str(self.file), key], env=dict(os.environ, PYTHONPATH=str(package))
        )) for key in ("1", "2")]
        for worker in workers:
            try:
                self.assertEqual(worker.wait(timeout=25), 0)
            except subprocess.TimeoutExpired:
                worker.kill()
                raise
        status = Ledger(self.registry, self.hub).status("demo-1")
        self.assertEqual([t["state"] for t in status["tasks"]], ["reported", "reported"])
        for name in ("aggregate", "tests"):
            self.assertEqual(Path("src", name, "calls").read_text().splitlines(), [f"d-{name}"])

    def test_interruption_after_handoff_recovers_only_proven_run(self):
        self.assigned()
        Path("fixture.json").write_text(json.dumps([self.registry, self.hub]), encoding="utf-8")
        package = Path(thinkrelay.__file__).resolve().parents[1]
        child = subprocess.run([sys.executable, "-BPS", str(self.file), "interrupt"],
                               env=dict(os.environ, PYTHONPATH=str(package)), timeout=20)
        self.assertEqual(child.returncode, 74)
        ledger = Ledger(self.registry, self.hub)
        did = "d-aggregate"
        self.assertEqual(ledger.recover(), [did])
        self.assertEqual(ledger.recover(), [])
        receipt = json.loads(Path("src/aggregate/receipt").read_text(encoding="utf-8"))
        ledger.run_parallel([did], {"s": self.work})
        self.assertEqual(self.calls, [])
        pending = ledger.status("demo-1")["tasks"][0]
        self.assertEqual(pending["state"], "unknown")
        self.assertEqual(pending["launch_id"], receipt["run_id"])
        self.assertIsNone(pending["run_id"])
        with self.assertRaises(Refusal):
            ledger.recover_profile(did, **dict(receipt, run_id="another"), evidence_ref="bad")
        self.assertEqual(ledger.status("demo-1")["tasks"][0]["state"], "unknown")
        ledger.recover_profile(did, **receipt, evidence_ref="spoke-proof")
        ledger = Ledger(self.registry, self.hub)
        self.assertEqual(ledger.profile(did)["observation_evidence_ref"], "spoke-proof")
        task = ledger.status("demo-1")["tasks"][0]
        self.assertEqual(task["run_id"], receipt["run_id"])
        self.assertEqual(task["state"], "running")
        dispatch = self.dispatches[0]
        result = dict(dispatch, kind="result", sender="s", recipient="h", message_id="late",
                      reply_to=dispatch["message_id"],
                      payload=dict(run_id=receipt["run_id"], evidence_ref="done",
                                   artifact_ref="code", target_sha="b" * 40))
        ledger.reconcile(did, "reported", "done", result=result)
        status = ledger.verify(did, tests_ref="tested", artifact_ref="code", target_sha="b" * 40)
        self.assertEqual(status["tasks"][0]["state"], "verified")
        self.assertFalse(status["complete"])  # The independent test task is still open.

    def test_authorized_fallback_reaches_worker_and_survives_reopen(self):
        self.config["policy"]["roles"]["spoke"]["alternatives"] = [PROFILES["t"].copy()]
        caps = self.config["capabilities"]
        caps["s"][0]["selectable"] = False
        caps["s"].append(caps["t"][0].copy())
        self.assigned().run_parallel(["d-aggregate"], {"s": self.work})
        self.assertEqual(self.calls, [PROFILES["t"]])
        record = Ledger(self.registry, self.hub).profile("d-aggregate")
        self.assertEqual(record["requested"], PROFILES["s"])
        self.assertEqual(record["selected"], PROFILES["t"])
        self.assertEqual(record["observed"], PROFILES["t"])
        self.assertEqual(record["selection_reason"], "not_selectable")

    def test_cost_unknown_and_required_observation_unavailable(self):
        self.config["capabilities"]["s"][0]["additional_cost"] = None
        self.config["capabilities"]["t"][0]["observable"] = False
        ledger = self.assigned()
        ledger.run_parallel(["d-aggregate", "d-tests"], {"s": self.work, "t": self.work})
        self.assertEqual(self.calls, [])
        tasks = ledger.status("demo-1")["tasks"]
        self.assertEqual({t["hold_reason"] for t in tasks}, {"cost_unverified", "not_observable"})

    def test_policy_cannot_be_relaxed_after_receipt(self):
        self.assigned()
        self.config["policy"]["tasks"]["tests"]["require_observation"] = False
        self.config["capabilities"]["t"][0]["observable"] = False
        ledger = Ledger(self.registry, self.hub)
        tasks = ledger.run_parallel(["d-tests"], {"t": self.work})["tasks"]
        self.assertEqual(tasks[1]["state"], "held")
        self.assertEqual(tasks[1]["hold_reason"], "changed_policy")
        self.assertEqual(self.calls, [])

    def test_required_observation_cannot_be_bypassed_by_reconciliation(self):
        ledger = self.assigned()
        ledger.run_parallel(["d-tests"], {"t": lambda *_: dict(state="failed", evidence_ref="lost")})
        reopened = Ledger(self.registry, self.hub)
        for state in ("running", "failed"):
            with self.assertRaises(Refusal):
                reopened.reconcile("d-tests", state, "evidence")
        task = reopened.status("demo-1")["tasks"][1]
        self.assertEqual(task["state"], "unknown")
        self.assertEqual(task["profile"]["observation_status"], "unverified")

    def test_parallel_policy_cannot_be_removed_to_bypass_the_gate(self):
        self.assigned()
        del self.registry["projects"]["A"]["parallel"]
        with self.assertRaises(Refusal):
            Ledger(self.registry, self.hub).start("d-aggregate", self.calls.append, cost=0)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    if sys.argv[1] == "interrupt":
        interrupted_worker()
    else:
        race_worker(sys.argv[1])
