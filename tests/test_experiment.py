"""CPU experiments use disposable projects, simulated roles and generated data only."""
import hashlib
import json
import os
import subprocess
import time
import unittest
from unittest.mock import patch

import test_stage
import test_stage_evidence
from thinkrelay import experiment, manual, stage, stage_runner
from thinkrelay.adapter import digest, encode
from thinkrelay.validation import Hold

PROGRAM = b"""import os, sys, socket
from pathlib import Path
assert sys.argv[1:] == ["uniform", "3"]
assert not os.path.exists("/home") and not os.path.exists("/work/.git")
assert not os.getenv("CODEX_THREAD_ID")
assert socket.if_nameindex() == [(1, 'lo')]
assert not os.access('input.bin', os.W_OK)
assert not os.access('program.py', os.W_OK)
assert Path('input.bin').stat().st_size > 65536
print('SYNTHETIC-OUTPUT')
print('SYNTHETIC-STDERR', file=sys.stderr)
"""


class Project(test_stage_evidence.Base):
    def setUp(self):
        super().setUp()
        self.area = self.root / ".thinkrelay/artifacts"
        self.job = self.area / "experiments" / "measure"
        self.job.mkdir(parents=True)
        self.program = self.job / "program.py"
        self.source = self.job / "input.bin"
        self.program.write_bytes(PROGRAM)
        self.source.write_bytes(b"SYNTHETIC-INPUT\n" * 131072)
        self.opts = dict(argv=["uniform", "3"], wall_seconds=5, memory_mib=128,
                         output_bytes=4096, metrics=["count", "progress", "passed"])

    def describe(self):
        return experiment.describe(self.root, "measure", **self.opts)

    def prepare_job(self):
        self.scope["checks"] = [self.scope["checks"][0], self.describe()]
        self.begin()
        for name in ("implementation", "test"):
            self.submit(name)
        self.target = self.action("build")["target"]
        with patch.object(stage_runner, "execute", return_value=10):
            self.action("run", id="test")

    def run_job(self):
        return self.action("run", id="measure")


class Approval(Project):
    def test_bound_inputs(self):
        approved = self.describe()
        self.assertEqual(approved["spec"]["input_sha256"], hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertEqual(approved["spec"]["program_sha256"], hashlib.sha256(PROGRAM).hexdigest())
        self.assertNotIn("SYNTHETIC-", str(approved))
        self.assertNotIn(str(self.root), str(approved))
        self.scope["checks"].append(approved)
        self.connect()
        with self.assertRaises(Hold):
            self.proposal()  # legacy evidence rules
        self.scope["evidence"] = test_stage_evidence.POLICY
        plan = self.proposal()
        self.scope["checks"][-1]["spec"]["argv"].reverse()
        with self.listener(), self.assertRaisesRegex(Hold, "decision_mismatch"):
            self.issue(plan)
        self.scope["checks"][-1]["spec"]["argv"].reverse()
        self.program.write_bytes(b"raise RuntimeError()")
        with self.assertRaises(Hold):
            self.proposal()

    def test_no_open_namespace_or_unowned_paths(self):
        for name in ("../measure", "a/b", "/tmp", "", "measure\n", 3, None):
            with self.subTest(name=name), self.assertRaises(Hold):
                experiment.describe(self.root, name, **self.opts)
        self.source.rename(self.job / "saved")
        self.source.symlink_to("saved")
        with self.assertRaises(Hold):
            self.describe()
        self.source.unlink()
        os.link(self.job / "saved", self.source)
        with self.assertRaises(Hold):
            self.describe()

    def test_changed_input_never_runs(self):
        self.prepare_job()
        self.source.write_bytes(b"!" * self.source.stat().st_size)
        with patch.object(experiment, "_run") as child, self.assertRaises(Hold):
            self.run_job()
        child.assert_not_called()
        self.assertTrue(self.action("status")["hold"])
        self.assertFalse(list(self.area.rglob("output.bin")))

    def test_id_only_and_unknown_result(self):
        self.prepare_job()
        with self.assertRaises(Hold):
            self.action("run", id="measure", argv=["other"])
        with patch.object(experiment, "execute", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.run_job()
        self.assertEqual(self.action("status")["pending_operation"], "measure")
        with self.assertRaisesRegex(Hold, "outcome_unknown"):
            self.run_job()

    def test_program_substitution_after_approval(self):
        self.prepare_job()
        self.program.write_bytes(b"#" * len(PROGRAM))
        with patch.object(experiment, "_run") as child, self.assertRaisesRegex(Hold, "experiment_changed"):
            self.run_job()
        child.assert_not_called()

    def test_detect_replacement_while_copying(self):
        self.prepare_job()
        original = experiment.experiment_io.copy_checked

        def copy(source, dest, **kwargs):
            original(source, dest, **kwargs)
            if dest.name.endswith("input.bin"):
                self.source.rename(self.job / "previous")
                self.source.write_bytes(b"new")

        with patch.object(experiment.experiment_io, "copy_checked", side_effect=copy), \
             patch.object(experiment, "_run") as child, self.assertRaisesRegex(Hold, "experiment_changed"):
            self.run_job()
        child.assert_not_called()

    def test_expired_while_copying(self):
        self.prepare_job()
        original = experiment.experiment_io.copy_checked

        def copy(source, dest, **kwargs):
            with patch.object(time, "time", return_value=self.scope["expires_at"] + 10):
                original(source, dest, **kwargs)

        with patch.object(experiment.experiment_io, "copy_checked", side_effect=copy), \
             patch.object(experiment, "_run") as child, self.assertRaisesRegex(Hold, "decision_expired"):
            self.run_job()
        child.assert_not_called()

    def test_old_invitation_not_upgraded(self):
        self.scope["checks"].append(self.describe())
        self.scope["evidence"] = test_stage_evidence.POLICY
        self.connect()
        registration = json.loads(self.registry.read_bytes())
        del registration["data"]["manual_setup"]["experiment_version"]
        registration["digest"] = digest(encode(registration["data"]))
        self.registry.write_bytes(encode(registration))
        with self.listener(), self.assertRaisesRegex(Hold, "new_connection_required"):
            self.issue()

    def test_no_approval_reuse_for_a_changed_limit(self):
        self.scope["checks"].append(self.describe())
        self.scope["evidence"] = test_stage_evidence.POLICY
        self.connect()
        plan = self.proposal()
        spec = self.scope["checks"][-1]["spec"]
        for name, change in (("wall_seconds", 6), ("memory_mib", 256), ("output_bytes", 4097),
                             ("metrics", ["count"])):
            with self.subTest(name=name), patch.dict(spec, {name: change}), self.listener(), \
                 self.assertRaisesRegex(Hold, "decision_mismatch"):
                self.issue(plan)

    def test_incomplete_output_not_published(self):
        self.prepare_job()
        original = experiment.project._create

        def partial(folder, name, data):
            original(folder, name, data[:2])
            raise OSError("SYNTHETIC-ERROR")

        with patch.object(experiment, "_run", return_value=b"secret"), \
             patch.object(experiment.project, "_create", side_effect=partial), \
             self.assertRaisesRegex(Hold, "experiment_unverified"):
            self.run_job()
        self.assertFalse(list(self.area.rglob("output.bin")))
        self.assertNotIn("SYNTHETIC-ERROR", str(self.action("status")))

    def test_invalid_order_and_unauthorized_keys(self):
        self.connect()
        self.scope["evidence"] = test_stage_evidence.POLICY
        task = self.describe()
        first = self.scope["checks"][0]
        for checks in ([task, first], [first, task, task], [first, dict(task, id="another")],
                       [first, dict(task, argv=["extra"])], [first, dict(task, files=["other"])]):
            with self.subTest(), self.assertRaises(Hold):
                self.scope["checks"] = checks
                self.proposal()


@unittest.skipUnless(os.environ.get("THINKRELAY_TEST_BWRAP") == "1", "needs isolated Linux namespaces")
class Boundary(Project):
    def test_private_artifact_and_only_approved_metrics(self):
        self.opts["metrics"] = ["count", "progress"]
        self.prepare_job()
        report = self.run_job()
        self.assertEqual(report["checks"][-1], dict(slot="measure", metrics={"count": 1, "progress": 100}))
        output, = self.area.rglob("output.bin")
        self.assertEqual(output.read_bytes(), b"SYNTHETIC-OUTPUT\n")
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(Hold, "check_not_available"):
            self.run_job()
        brief = self.action("assign", slot="reviewer")
        self.action("started", slot="reviewer", task="review")
        self.action("review", task="review", target=self.target, verdict="accept", evidence=test_stage_evidence.AGENT)
        receipt = stage.partner_command(self.root, self.tp, "stage-collect", self.rid)
        self.assertEqual(receipt["status"], "collected")
        for secret in ("SYNTHETIC-", "uniform", str(self.job), "program_sha256", "input.bin"):
            self.assertNotIn(secret, json.dumps([report, brief, receipt]))
        self.assertEqual(self.git("rev-parse", "HEAD").decode().strip(), self.base)

    def test_oversized_output_blocked(self):
        self.opts["output_bytes"] = 5
        self.prepare_job()
        with self.assertRaisesRegex(Hold, "experiment_output_limit"):
            self.run_job()
        self.assertFalse(list(self.area.rglob("output.bin")))
        with self.assertRaises(Hold):
            self.action("assign", slot="reviewer")

    def test_cannot_write_input_or_see_registry(self):
        self.program.write_text("open('input.bin', 'wb').write(b'changed')")
        self.prepare_job()
        before = self.source.read_bytes()
        with self.assertRaisesRegex(Hold, "experiment_or_isolation_failed"):
            self.run_job()
        self.assertEqual(self.source.read_bytes(), before)
        self.assertFalse(list(self.area.rglob("output.bin")))

    def test_timeout(self):
        self.program.write_text("import time\ntime.sleep(25)")
        self.opts["wall_seconds"] = 1
        self.prepare_job()
        with self.assertRaisesRegex(Hold, "timeout"):
            self.run_job()
        self.assertFalse(list(self.area.rglob("output.bin")))

    def test_withdrawal_while_running(self):
        self.program.write_text("import time\ntime.sleep(30)")
        self.prepare_job()
        processes = []
        original = subprocess.Popen

        def spawn(command, **kwargs):
            p = original(command, **kwargs)
            if command[0] == "/usr/bin/bwrap":
                processes.append(p)
                manual.exchange(self.root, self.tp, "stop", self.rid)
            return p

        with patch.object(subprocess, "Popen", side_effect=spawn), self.assertRaisesRegex(Hold, "stage_inactive"):
            self.run_job()
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll())
        self.assertFalse(list(self.area.rglob("output.bin")))

    def test_large_input_no_metric_granted(self):
        with self.source.open("wb") as stream:
            for _ in range(64):
                stream.write(b"x" * (1 << 20))
        self.opts["metrics"] = []
        self.prepare_job()
        self.assertEqual(self.run_job()["checks"][-1], {"slot": "measure", "metrics": {}})
