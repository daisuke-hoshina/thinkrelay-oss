"""Disposable stage pairs, synthetic inputs and simulated resource conflicts only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import test_experiment
import test_stage_evidence
from thinkrelay import long_job, long_runner, stage
from thinkrelay.adapter import digest, encode
from thinkrelay.validation import Hold


# The approved script is *local*. It is not supplied by the model.
PAIRED = b"""import os, sys, resource
from pathlib import Path
assert resource.getrlimit(resource.RLIMIT_NPROC) == (1, 1)
assert resource.getrlimit(resource.RLIMIT_AS) == (64<<20, 64<<20)
assert resource.getrlimit(resource.RLIMIT_CPU) == (2, 2)
assert not os.path.exists('/home') and not os.path.exists('/work/.git')
assert not os.access('input.bin',os.W_OK)
assert not os.getenv('CODEX_THREAD_ID')
assert Path('input.bin').read_bytes().startswith(b'SYNTHETIC-INPUT')
assert sys.argv[2:] == ['uniform', '3']
if sys.argv[1] == 'simulator':
    for request in sys.stdin.buffer:
        print(int(request) * 2, flush=True)
else:
    assert sys.argv[1] == 'worker'
    for n in (12, 33):
        print('?' + str(n), flush=True)
        assert int(sys.stdin.buffer.readline()) == n * 2
    sys.stdout.buffer.write(b'!SYNTHETIC-RESULT\\n')
"""

PAUSE = b"""import sys, os
from pathlib import Path
path = Path('checkpoint.bin')
if not path.exists():
    sys.stdout.buffer.write(b'SYNTHETIC-STATE')
    sys.exit(75)
assert path.read_bytes() == b'SYNTHETIC-STATE'
assert not os.access(path, os.W_OK)
print('SYNTHETIC-RESUMED')
"""


class Project(test_experiment.Project):
    def setUp(self):
        super().setUp()
        self.opts.update(cpu_seconds=5, processes=1, monitor="cpu")
        self.program.write_bytes(PAUSE)

    def describe(self):
        return long_job.describe(self.root, "measure", **self.opts)

    def preview(self):
        return stage.propose_resume(self.root, self.tp, self.rid)

    def resume(self, grant, decision="resume-1", **extra):
        return stage.resume(self.root, self.tp, self.rid, approved=grant,
                            decision_id=decision, normal_only=True, **extra)

    def mock_run(self, sensor):
        return stage.execute(self.root, self.bound, "run", self.rid, {"id": "measure"}, sensor=sensor)

    def pause(self):
        self.prepare_job()
        paused = self.run_job()
        self.assertEqual(paused["paused"], {"slot": "measure", "attempt": 1})
        self.assertFalse(paused["approval"]["active"])
        self.assertIsNone(paused["pending_operation"])
        self.assertEqual(len(paused["checks"]), 1)
        self.assertNotIn("sha256", json.dumps(paused))
        self.assertNotIn("SYNTHETIC-", json.dumps(paused))
        return self.preview()


class Contracts(Project):
    def test_policy_can_be_the_first_import(self):
        # The installer imports files in filesystem order, unlike CLI startup.
        package = Path(long_job.__file__).resolve().parents[1]
        subprocess.run([sys.executable, "-IBS", "-c",
                        "import sys; sys.path.insert(0,sys.argv[1]); import thinkrelay.stage_policy",
                        str(package)], env={"PATH": "/usr/bin:/bin"}, timeout=10, check=True)

    def test_profile_and_whole_job_limits_are_frozen(self):
        self.opts.update(wall_seconds=120, processes=2)
        self.scope["checks"] = [self.scope["checks"][0], self.describe()]
        self.scope["evidence"] = test_stage_evidence.POLICY
        self.connect()
        approval = self.proposal()
        spec = self.scope["checks"][-1]["spec"]
        for name, value in [("wall_seconds", 140), ("processes", 1), ("cpu_seconds", 6),
                            ("monitor", "mock_gpu"), ("argv", ["different"])]:
            with self.subTest(name=name), patch.dict(spec, {name: value}), self.listener(), \
                 self.assertRaisesRegex(Hold, "decision_mismatch"):
                self.issue(approval)
        registration = json.loads(self.registry.read_bytes())
        del registration["data"]["manual_setup"]["long_job_version"]
        registration["digest"] = digest(encode(registration["data"]))
        self.registry.write_bytes(encode(registration))
        with self.listener(), self.assertRaisesRegex(Hold, "new_connection_required"):
            self.issue(approval)

    def test_bad_limits_refused(self):
        for key, bad in [("processes", 3), ("processes", True), ("monitor", "gpu"),
                         ("cpu_seconds", 0), ("cpu_seconds", 1.0), ("wall_seconds", 86401),
                         ("memory_mib", 513), ("output_bytes", 1 << 21)]:
            with patch.dict(self.opts, {key: bad}), self.subTest(key=key), self.assertRaises(Hold):
                self.describe()

    def test_ambiguous_start_is_never_replayed(self):
        self.prepare_job()
        with patch.object(long_runner, "run", side_effect=InterruptedError) as runner:
            with self.assertRaises((InterruptedError, Hold)):
                self.run_job()
            for action in (self.run_job, self.preview, lambda: self.resume({})):
                with self.assertRaises(Hold):
                    action()
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(self.action("status")["pending_operation"], "measure")

    def test_resource_conflict_before_launch(self):
        self.opts["monitor"] = "mock_gpu"
        self.prepare_job()
        with patch.object(long_runner, "_spawn") as start, self.assertRaises(Hold):
            self.mock_run(lambda: ("busy", time.monotonic()))
        start.assert_not_called()
        self.assertTrue(self.action("status")["hold"])

    def test_stale_monitor_no_launch(self):
        self.opts["monitor"] = "mock_gpu"
        self.prepare_job()
        with patch.object(long_runner, "_spawn") as start, self.assertRaises(Hold):
            self.mock_run(lambda: ("free", time.monotonic() - 30))
        start.assert_not_called()

    def test_unobserved_sensor_never_grants_access(self):
        self.opts["monitor"] = "mock_gpu"
        self.prepare_job()
        with patch.object(long_runner, "_spawn") as start, self.assertRaises(Hold):
            self.run_job()
        start.assert_not_called()


@unittest.skipUnless(os.environ.get("THINKRELAY_TEST_BWRAP") == "1", "needs isolated Linux namespaces")
class Boundary(Project):
    def test_closed_loop_local_only_and_review(self):
        self.opts.update(processes=2)
        self.program.write_bytes(PAIRED)
        self.prepare_job()
        report = self.run_job()
        self.assertEqual(report["checks"][-1], dict(slot="measure", metrics={
            "count": 1, "progress": 100, "passed": True}))
        output, = self.area.rglob("output.bin")
        self.assertEqual(output.read_bytes(), b"SYNTHETIC-RESULT\n")
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        brief = self.action("assign", slot="reviewer")
        self.action("started", slot="reviewer", task="review")
        self.action("review", task="review", target=self.target, verdict="accept",
                    evidence=test_stage_evidence.AGENT)
        receipt = stage.partner_command(self.root, self.tp, "stage-collect", self.rid)
        self.assertEqual(receipt["status"], "collected")
        for secret in ("SYNTHETIC-", "uniform", str(self.job), "program_sha256", "input.bin"):
            self.assertNotIn(secret, json.dumps([report, brief, receipt]))

    def test_resume_once(self):
        grant = self.pause()
        with self.assertRaises(Hold):
            self.run_job()
        with self.assertRaises(Hold):
            self.action("assign", slot="reviewer")
        with self.assertRaises(Hold):
            self.resume(grant, decision="one")
        with self.assertRaises(Hold):
            self.resume(dict(grant, checkpoint_sha256="f" * 64))
        with self.assertRaises(Hold):
            stage.resume(self.root, self.bound, self.rid, approved=grant,
                         decision_id="bad", normal_only=True)
        result = self.resume(grant)
        self.assertIsNone(result["paused"])
        self.assertEqual(result["checks"][-1]["metrics"]["count"], 1)
        output, = self.area.rglob("output.bin")
        self.assertEqual(output.read_bytes(), b"SYNTHETIC-RESUMED\n")
        for method in (self.preview, self.run_job, lambda: self.resume(grant, "retry")):
            with self.assertRaises(Hold):
                method()

    def test_checkpoint_substitution(self):
        grant = self.pause()
        checkpoint, = self.area.rglob("checkpoint.bin")
        checkpoint.write_bytes(b"MODIFIED")
        with patch.object(long_runner, "_spawn") as start, self.assertRaises(Hold):
            self.resume(grant)
        start.assert_not_called()

    def test_input_substitution(self):
        grant = self.pause()
        self.source.write_bytes(b"changed")
        with patch.object(long_runner, "_spawn") as start, self.assertRaises(Hold):
            self.resume(grant)
        start.assert_not_called()

    def test_expired_or_stopped_stage(self):
        grant = self.pause()
        with patch.object(time, "time", return_value=self.scope["expires_at"] + 1), self.assertRaises(Hold):
            self.resume(grant)
        stage.partner_command(self.root, self.tp, "stage-stop", self.rid)
        with self.assertRaises(Hold):
            self.resume(grant)

    def test_resume_interrupted_after_intent(self):
        grant = self.pause()
        with patch.object(long_runner, "run", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.resume(grant)
        self.assertEqual(self.action("status")["pending_operation"], "measure")
        with self.assertRaises(Hold):
            self.resume(grant, "replacement")
        with self.assertRaises(Hold):
            self.run_job()

    def interrupted(self, cause):
        self.opts.update(processes=2, monitor="mock_gpu")
        self.program.write_bytes(b"import time\ntime.sleep(20)")
        self.prepare_job()
        owned = []
        spawn = long_runner._spawn

        def remember(*args, **kwargs):
            child = spawn(*args, **kwargs)
            owned.append(child)
            return child

        def sample():
            if len(owned) == 2:
                if cause == "lost":
                    raise OSError("SYNTHETIC-FAULT")
                if cause == "withdraw":
                    stage.partner_command(self.root, self.tp, "stage-stop", self.rid)
                else:
                    return "busy", time.monotonic()
            return "free", time.monotonic()

        with subprocess.Popen(["/usr/bin/sleep", "25"]) as control:
            try:
                with patch.object(long_runner, "_spawn", side_effect=remember), self.assertRaises(Hold):
                    self.mock_run(sample)
                self.assertEqual(len(owned), 2)
                self.assertTrue(all(proc.poll() is not None for proc in owned))
                self.assertIsNone(control.poll())
                self.assertFalse(list(self.area.rglob("output.bin")))
                self.assertFalse(list(self.area.rglob("checkpoint.bin")))
                self.assertNotIn("SYNTHETIC-FAULT", str(self.action("status")))
            finally:
                control.terminate()

    def test_busy_in_flight(self):
        self.interrupted("busy")

    def test_monitor_fails_in_flight(self):
        self.interrupted("lost")

    def test_revoked_in_flight(self):
        self.interrupted("withdraw")

    def test_combined_output_quota(self):
        self.opts.update(processes=2, output_bytes=20)
        self.program.write_bytes(PAIRED)
        self.prepare_job()
        with self.assertRaisesRegex(Hold, "experiment_output_limit"):
            self.run_job()
        self.assertFalse(list(self.area.rglob("output.bin")))

    def test_no_checkpoint_on_empty_or_uncertain_exit(self):
        self.program.write_bytes(b"import sys; sys.exit(75)")
        self.prepare_job()
        with self.assertRaises(Hold):
            self.run_job()
        with self.assertRaises(Hold):
            self.preview()

    def test_deadline(self):
        self.opts.update(wall_seconds=1, cpu_seconds=2)
        self.program.write_bytes(b"import time; time.sleep(15)")
        self.prepare_job()
        with self.assertRaisesRegex(Hold, "timeout"):
            self.run_job()

    @unittest.skipUnless(os.environ.get("THINKRELAY_TEST_LONG_CPU") == "1", "65-second CPU fixture")
    def test_over_sixty_seconds(self):
        self.opts.update(processes=2, wall_seconds=120)
        self.program.write_bytes(b"import time; time.sleep(65)\n" + PAIRED)
        self.prepare_job()
        started = time.monotonic()
        report = self.run_job()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 120)
        self.assertGreaterEqual(elapsed, 65)
        self.assertTrue(report["checks"][-1]["metrics"]["passed"])

    def test_resume_reservation_precedes_work(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        entered, finish = Event(), Event()
        grant = self.pause()
        original = long_runner.run

        def parked(*args, **kwargs):
            entered.set()
            if not finish.wait(8):
                raise AssertionError("missed competing resume")
            return original(*args, **kwargs)

        with patch.object(long_runner, "run", side_effect=parked) as start, ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.resume, grant)
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaises(Hold):
                    self.resume(grant, "competing")
                self.assertEqual(self.action("status")["pending_operation"], "measure")
            finally:
                finish.set()
            self.assertIsNone(first.result()["paused"])
            self.assertEqual(start.call_count, 1)

    def test_consumed_decision_cannot_authorize_another_pause(self):
        self.program.write_bytes(b"import sys; print('saved'); sys.exit(75)")
        first = self.pause()
        report = self.resume(first)
        self.assertEqual(report["paused"]["attempt"], 2)
        second = self.preview()
        self.assertNotEqual(first, second)
        with self.assertRaises(Hold):
            self.resume(first, "other")
        with self.assertRaisesRegex(Hold, "decision_used"):
            self.resume(second)
        self.assertEqual(self.resume(second, "second")["paused"]["attempt"], 3)

    def test_peer_failure_discards_output(self):
        self.program.write_bytes(b"import sys\nif sys.argv[1]=='simulator':sys.exit(1)\nprint('!data')")
        self.opts.update(processes=2)
        self.prepare_job()
        with self.assertRaises(Hold):
            self.run_job()
        self.assertFalse(list(self.area.rglob("output.bin")))

    def test_no_implicit_sensor_when_resuming(self):
        self.opts.update(monitor="mock_gpu")
        self.prepare_job()
        self.mock_run(lambda: ("free", time.monotonic()))
        grant = self.preview()
        with patch.object(long_runner, "_spawn") as start, self.assertRaises(Hold):
            self.resume(grant, sensor=lambda: ("busy", time.monotonic()))
        start.assert_not_called()
        with self.assertRaises(Hold):
            self.resume(grant, "other", sensor=lambda: ("free", time.monotonic()))

    def test_stalled_monitor_stops_its_child_even_before_returning(self):
        self.opts.update(monitor="mock_gpu")
        self.program.write_bytes(b"import time; time.sleep(10)")
        self.prepare_job()
        owned, observed = [], []
        spawn = long_runner._spawn

        def remember(*args, **kwargs):
            child = spawn(*args, **kwargs)
            owned.append(child)
            return child

        def stalled():
            if owned:
                time.sleep(1.4)
                observed.append(owned[0].poll())
            return "free", time.monotonic()

        with patch.object(long_runner, "_spawn", side_effect=remember), \
                self.assertRaisesRegex(Hold, "job_monitor_unavailable"):
            self.mock_run(stalled)
        self.assertEqual(len(observed), 1)
        self.assertIsNotNone(observed[0])

    def test_payload_budget_enforced_for_child_processes(self):
        self.program.write_bytes(b"""import os
try:
    pid = os.fork()
except BlockingIOError:
    print("bounded")
else:
    if pid == 0:
        os._exit(0)
    os.waitpid(pid, 0)
    raise AssertionError("unexpected additional process")
""")
        self.prepare_job()
        self.assertTrue(self.run_job()["checks"][-1]["metrics"]["passed"])
