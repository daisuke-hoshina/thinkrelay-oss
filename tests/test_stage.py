"""Only disposable Git projects, simulated Desktop roles and a synthetic GPU sensor."""

from contextlib import contextmanager
from copy import deepcopy
import json
import os
import subprocess
import time
import unittest
from unittest.mock import patch

import test_adapter
import test_session_setup
from thinkrelay import manual, manual_approval, manual_session, session_setup, stage, stage_runner
from thinkrelay.cli import _arguments
from thinkrelay.session_check import check_session
from thinkrelay.validation import Hold

OBSERVED = dict(model="claude-opus-5-6", effort="high")
BEGIN = dict(OBSERVED, normal_only=True)
IMPL = {"src/core.py": "def twice(n): return n * 2\n", "src/units.txt": "count\n"}
TEST = {"tests/check.py": """import os, socket, pathlib, sys
assert not os.path.exists('/work/.git') and not os.path.exists('/work/local.txt')
assert not os.path.exists('/work/notes.txt') and not os.path.exists('/dev/nvidia0')
assert not os.path.exists('/home') and not os.getenv('CODEX_THREAD_ID')
assert not os.access('/work/src/core.py',os.W_OK)
assert socket.if_nameindex() == [(1, 'lo')]
sys.path.insert(0, '/work/src')
from core import twice
assert twice(3) == 6 and pathlib.Path("src/units.txt").read_text().strip() == "count"
print("forbidden test log",file=sys.stderr)
"""}


class Fixture(test_adapter.Prepared):
    step = test_session_setup.Setup.step
    prepare = test_session_setup.Setup.prepare
    hub = test_session_setup.Setup.hub
    invitation = test_session_setup.Setup.invitation

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID="fake-tp", CODEX_SESSION_ID="fake-tp"))
        self.store = self.root / ".thinkrelay/sessions"
        self.registry = self.store / "connect.json"
        self.proc = self.home / "claude"
        self.proc.symlink_to("/usr/bin/sleep")
        self.rid = "stage-one"
        for path, value in (("spec.txt", "double this"), ("notes.txt", "hidden"), ("local.txt", "private-row"),
                            ("measure.awk", '{ print $0; if ($1!="private-row") exit 1 }'),
                            ("evaluate.py", "print('forbidden log')")):
            (self.root / path).write_text(value)
            self.git("add", path)
        self.git("commit", "-qm", "inputs")
        self.base = self.git("rev-parse", "HEAD").decode().strip()
        (self.root / "spec.txt").write_text("dirty")
        self.scope = dict(base=self.base, purpose="Double a number", acceptance="six for three",
                          expires_at=int(time.time()) + 180, local=["local.txt", "measure.awk", "evaluate.py"],
                          roles={k: dict(OBSERVED, read=["spec.txt"] if k == "implementation" else [],
                                         write=list(files)) for k, files in
                                 [("hub", {}), ("implementation", IMPL), ("test", TEST), ("reviewer", {})]},
                          checks=[dict(id="test", argv=["/usr/bin/python3", "-IBS", "tests/check.py"],
                                       files=[*IMPL, *TEST], seconds=5, resource="cpu"),
                                  dict(id="experiment", argv=["/usr/bin/mawk", "-f", "measure.awk", "local.txt"],
                                       files=["measure.awk", "local.txt"], seconds=5, resource="cpu"),
                                  dict(id="evaluation", argv=["/usr/bin/python3", "-IBS", "evaluate.py"],
                                       files=["evaluate.py"], seconds=5, resource="cpu")])

    def connect(self, legacy=False):
        self.invitation_info = self.prepare(tp_approval=legacy, stage=not legacy, lang="ja")
        child = subprocess.Popen([self.proc, "120"])
        self.addCleanup(child.wait, timeout=5)
        self.addCleanup(child.terminate)
        self.enterContext(patch.object(manual_session, "claude_parent", return_value=manual_session.process(child.pid)))
        if not legacy:
            with self.assertRaisesRegex(Hold, "wrong_connection_mode"):
                self.hub("start", "--tp-approval")
        self.hub("start", "--tp-approval" if legacy else "--stage")
        self.step("accept", "reuse_connection")
        self.tp = session_setup.partner(self.root, "sample")
        self.bound = manual.attach(self.root, manual._actor(self.root, "sample", self.invite, "fixture", enroll=False))

    @contextmanager
    def listener(self):
        fd = os.open(self.store, os.O_DIRECTORY | os.O_RDONLY)
        try:
            with manual_session.listener(fd, "manual-" + self.invite + ".json"):
                yield
        finally:
            os.close(fd)

    def proposal(self):
        return stage.propose(self.root, self.tp, self.rid, self.scope)

    def issue(self, approved=None, *, normal=True):
        return stage.issue(self.root, self.tp, self.rid, self.scope,
                           approved=approved or self.proposal(), decision_id="one", normal_only=normal)

    def action(self, op, **payload):
        return self.hub("stage", op, self.rid, text=json.dumps(payload))

    def ready(self):
        self.connect()
        with self.listener():
            self.assertEqual(self.issue()["status"], "pending")
        self.hub("take", self.rid)
        self.assertEqual(self.hub("ack", self.rid)["status"], "received")
        self.action("begin", **BEGIN)

    def build(self):
        self.ready()
        for name in ("test", "implementation"):
            brief = self.action("assign", slot=name)
            self.assertEqual(brief["sources"], {} if name == "test" else {"spec.txt": "double this"})
        for slot, files in (("implementation", IMPL), ("test", TEST)):
            self.action("submit", **OBSERVED, task=slot, slot=slot, files=files)
        return self.action("build")["target"]


class StageTests(Fixture):
    def test_opt_in_only(self):
        self.connect(legacy=True)
        self.step("prepare", "new_connection_required", stage=True)
        with self.listener(), self.assertRaisesRegex(Hold, "stage_connection_required"):
            self.issue()
        with self.assertRaisesRegex(Hold, "wrong_connection_mode"):
            self.hub("start", "--stage")

    def test_invitation_and_old_scope_do_not_mix(self):
        _, args = _arguments(["session", "prepare", "--stage", "--tp-approval"])
        self.assertEqual(session_setup.manage(self.root, **args)["reason"], "invalid_mode")
        self.connect()
        prompt = self.invitation_info["hub_prompt"]["text"]
        self.assertIn("工程", prompt)
        self.assertIn(prompt, (self.folder / "START.md").read_text())
        self.assertIn("./relay start --stage", (self.folder / "CLAUDE.md").read_text())
        old = manual_approval.proposal(self.tp, self.rid, "text", expires_at=int(time.time()) + 30)
        with self.listener():
            report = check_session(self.root, "sample")
            self.assertTrue(report["stage"])
            self.assertFalse(report["tp_approval"])
            with self.assertRaisesRegex(Hold, "stage_protocol_required"):
                manual_approval.submit(self.root, self.tp, self.rid, "text", approved=old, decision_id="old")
        with self.assertRaisesRegex(Hold, "check_listener"):
            self.issue()
        with self.assertRaisesRegex(Hold, "usage_unverified"):
            self.issue(normal=None)

    def test_owner_plan_tampering(self):
        self.connect()
        with self.listener():
            for key, val in (("destination", "other"), ("extra_cost_limit", False), ("retry", True),
                             ("max_per_role", 2), ("pair", "wrong"), ("inputs", {})):
                plan = self.proposal()
                plan[key] = val
                with self.assertRaisesRegex(Hold, "decision_mismatch"):
                    self.issue(plan)
            plan = self.proposal()
            self.scope["roles"]["test"]["effort"] = "xhigh"
            with self.assertRaisesRegex(Hold, "decision_mismatch"):
                self.issue(plan)
            self.issue()
            self.rid = "second"
            with self.assertRaisesRegex(Hold, "decision_used"):
                self.issue()

    def test_bad_paths_commands_and_egress(self):
        self.connect()
        original = deepcopy(self.scope)
        for key in ["local.txt", ".git/index", "../notes.txt", "tokens.json", "logs.jsonl", "private.pem"]:
            self.scope["roles"]["hub"]["read"] = [key]
            with self.assertRaises(Hold):
                self.proposal()
        self.scope = original
        for options in ({"resource": "gpu"}, {"argv": ["/bin/sh", "-c", "evil"]},
                        {"argv": ["/usr/bin/python3", "-c", "evil"]}, {"files": ["notes.txt"]},
                        {"seconds": True}, {"stdout": True}):
            backup = self.scope["checks"][1]
            self.scope["checks"][1] = dict(backup, **options)
            with self.assertRaises(Hold):
                self.proposal()
            self.scope["checks"][1] = backup

    def test_no_extra_outputs_replay_or_self_review(self):
        self.ready()
        self.action("assign", slot="implementation")
        with self.assertRaisesRegex(Hold, "assignment_not_available"):
            self.action("assign", slot="implementation")
        with self.assertRaisesRegex(Hold, "checks_required"):
            self.action("assign", slot="reviewer")
        with self.assertRaisesRegex(Hold, "write_out_of_scope"):
            self.action("submit", **OBSERVED, slot="implementation", task="a", files=TEST)
        with self.assertRaisesRegex(Hold, "unknown_field"):
            self.action("submit", **OBSERVED, slot="implementation", task="a", files=IMPL, log="bad")
        self.action("submit", **OBSERVED, slot="implementation", task="a", files=IMPL)
        self.action("assign", slot="test")
        with self.assertRaisesRegex(Hold, "task_reused"):
            self.action("submit", **OBSERVED, slot="test", task="a", files=TEST)
        with self.assertRaisesRegex(Hold, "stage_protocol_required"):
            self.hub("reply", self.rid, text="unreviewed")
        with self.assertRaisesRegex(Hold, "duplicate_field"):
            self.hub("stage", "assign", self.rid, text='{"slot":"x","slot":"y"}')

    def test_mismatch_holds_without_claiming_verified(self):
        self.ready()
        self.action("assign", slot="test")
        result = self.action("submit", slot="test", task="a", files=TEST, model="other", effort="high")
        self.assertEqual(result["hold"], "observation_mismatch")
        self.assertIsNone(result["roles"]["test"]["observed"])
        with self.assertRaisesRegex(Hold, "stage_blocked"):
            self.action("assign", slot="implementation")

    def test_changed_base_and_expiry(self):
        self.ready()
        with patch("thinkrelay.stage.time.time", return_value=self.scope["expires_at"] + 1):
            with self.assertRaisesRegex(Hold, "decision_expired"):
                self.action("assign", slot="test")
        self.git("commit", "-qm", "changed", "--allow-empty")
        with self.assertRaisesRegex(Hold, "base_changed"):
            self.action("assign", slot="test")

    def test_stop_interrupts_operation(self):
        self.build()
        def withdraw(task, files, verify, **kwargs):
            manual.exchange(self.root, self.tp, "stop", self.rid)
            verify()
            self.fail("continued after withdrawal")
        with patch.object(stage_runner, "execute", side_effect=withdraw):
            with self.assertRaisesRegex(Hold, "stage_inactive"):
                self.action("run", id="test")
        self.assertEqual(self.action("status")["interventions"], 1)
        self.assertEqual(self.hub("take", self.rid)["kind"], "stop")
        self.hub("ack-stop", self.rid)
        with self.assertRaisesRegex(Hold, "stage_inactive"):
            self.action("run", id="test")

    def test_crash_after_intent_no_reexecution(self):
        self.build()
        with patch.object(stage_runner, "execute", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.action("run", id="test")
        report = stage.status(self.root, session_setup.partner(self.root, "sample"), self.rid)
        self.assertEqual(report["pending_operation"], "test")
        with self.assertRaisesRegex(Hold, "outcome_unknown"):
            self.action("run", id="test")

    def test_candidate_tamper(self):
        self.build()
        area, = (self.root / ".thinkrelay/artifacts").glob("stage-*")
        (area / "submitted/src/core.py").write_text("changed")
        with self.assertRaises(Hold):
            self.action("run", id="test")

    def test_cli_status_is_bound_and_redacted(self):
        self.ready()
        from pathlib import Path
        env = dict(HOME=str(self.home), PATH="/usr/bin:/bin", PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        def run(actor):
            return subprocess.run(["/usr/bin/python3", "-BPS", "-m", "thinkrelay", "session",
                                   "stage-status", "--request-id", self.rid, "--project-id", "sample"],
                                  env=dict(env, CODEX_THREAD_ID=actor), capture_output=True, cwd=self.root)
        blocked = run("other")
        self.assertEqual(blocked.returncode, 2, blocked.stderr)
        self.assertEqual(json.loads(blocked.stdout)["decision"], "hold")
        valid = run("fake-tp")
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(json.loads(valid.stdout)["status"], "received")
        self.assertNotIn(b"local.txt", valid.stdout)
        self.assertNotIn(b"Double a number", valid.stdout)

    def test_concurrent_assignment_intent_granted_once(self):
        from concurrent.futures import ThreadPoolExecutor
        self.ready()
        def assign(_):
            try:
                return self.action("assign", slot="test")["slot"]
            except Hold as exc:
                return exc.args[0]
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(assign, range(2)))
        self.assertEqual(results.count("test"), 1)
        self.assertEqual(self.action("status")["assignments"], 1)

    def test_never_follow_committed_symlink(self):
        self.connect()
        (self.root / "link.txt").symlink_to("local.txt")
        self.git("add", "link.txt")
        self.git("commit", "-qm", "link")
        self.scope["base"] = self.git("rev-parse", "HEAD").decode().strip()
        self.scope["roles"]["hub"]["read"] = ["link.txt"]
        with self.assertRaisesRegex(Hold, "unverified_input"):
            self.proposal()

    def test_held_on_limit(self):
        self.ready()
        self.action("block", reason="limit")
        with self.assertRaisesRegex(Hold, "stage_blocked"):
            self.action("assign", slot="test")

    def test_reject_return_without_apply(self):
        target = self.build()
        with patch.object(stage_runner, "execute", return_value=4):
            for check in self.scope["checks"]:
                self.action("run", id=check["id"])
        review = self.action("assign", slot="reviewer")
        self.assertEqual(review["candidate"], {**IMPL, **TEST})
        with self.assertRaisesRegex(Hold, "review_mismatch"):
            self.action("review", **OBSERVED, task="review", target=self.base, verdict="accept")
        with self.assertRaisesRegex(Hold, "task_reused"):
            self.action("review", **OBSERVED, task="test", target=target, verdict="accept")
        self.action("review", **OBSERVED, task="review", target=target, verdict="reject")
        self.assertEqual(self.action("status")["status"], "answered")
        self.assertEqual(self.action("status")["verdict"], "reject")
        self.assertFalse((self.root / "src").exists())


    def test_collect_requires_frozen_candidate_and_happens_once(self):
        def collect():
            return stage.partner_command(self.root, self.tp, "stage-collect", self.rid)
        target = self.build()
        with self.assertRaisesRegex(Hold, "report_unavailable"):
            collect()
        with patch.object(stage_runner, "execute", return_value=5):
            for check in self.scope["checks"]:
                self.action("run", id=check["id"])
        self.action("assign", slot="reviewer")
        self.action("review", task="separate", target=target, verdict="accept", **OBSERVED)
        self.assertEqual(collect()["status"], "collected")
        with self.assertRaisesRegex(Hold, "report_unavailable"):
            collect()

    def test_independent_progress_and_stop_evidence(self):
        self.ready()
        for slot in ("implementation", "test"):
            self.action("assign", slot=slot)
            self.action("started", slot=slot, task=slot)
        report = stage.partner_command(self.root, self.tp, "stage-status", self.rid)
        self.assertEqual(report["starts_reported"], 2)
        self.assertEqual(report["roles"]["test"]["state"], "started_reported")
        with self.assertRaisesRegex(Hold, "task_changed"):
            self.action("submit", slot="test", task="replacement", files=TEST, **OBSERVED)
        self.assertEqual(stage.partner_command(self.root, self.tp, "stage-stop", self.rid)["status"],
                         "stop_requested")
        self.hub("take", self.rid)
        self.hub("ack-stop", self.rid)
        with self.assertRaisesRegex(Hold, "workers_unverified"):
            self.hub("stopped", self.rid, "none")
        self.hub("stopped", self.rid, "ended")
        self.assertEqual(self.action("status")["status"], "stop_received")

    def test_sensor_preflight_before_child(self):
        task = dict(self.scope["checks"][0], resource="mock_gpu")
        for reading in (False, None, 1):
            with patch.object(stage_runner.subprocess, "Popen") as spawn:
                with self.assertRaisesRegex(Hold, "resource_busy_or_unknown"):
                    stage_runner.execute(task, {n: b"" for n in task["files"]}, lambda: None,
                                         sensor=lambda: reading)
                spawn.assert_not_called()

    def test_unknown_sensor_in_desktop_cannot_enable_gpu(self):
        self.scope["checks"][0]["resource"] = "mock_gpu"
        self.build()
        with self.assertRaisesRegex(Hold, "resource_busy_or_unknown"):
            self.action("run", id="test")
        self.assertEqual(self.action("status")["status"], "hold")

    def test_startup_from_generated_folder_without_vendor(self):
        self.prepare(stage=True)
        binary = self.root.parent / "claude"
        binary.symlink_to("/usr/bin/python3")
        code = """
import json,subprocess,sys
def relay(*args,payload={}):
    print(subprocess.check_output(["./relay", *args],input=json.dumps(payload).encode(),
                                  timeout=10).decode().strip(),flush=True)
relay("start","--stage")
relay("wait")
relay("take","stage-one")
relay("ack","stage-one")
relay("stage","begin","stage-one",payload=dict(model="claude-opus-5-6",effort="high",normal_only=True))
relay("stage","assign","stage-one",payload=dict(slot="test"))
sys.stdin.readline()
"""
        env = dict(CLAUDE_CODE_SESSION_ID="fixture-room", PATH="/usr/bin:/bin")
        with subprocess.Popen([binary, "-IBS", "-c", code], env=env, cwd=self.folder,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as child:
            def result():
                import select
                self.assertTrue(select.select([child.stdout], [], [], 15)[0])
                return json.loads(child.stdout.readline())
            try:
                self.assertEqual(result()["scope"], "stage")
                self.step("accept", "reuse_connection")
                for _ in range(60):
                    if self.step("status")["listener"] == "waiting":
                        break
                    time.sleep(0.05)
                self.tp = session_setup.partner(self.root, "sample")
                self.issue()
                self.assertEqual(result()["pending"], [self.rid])
                self.assertEqual(result()["kind"], "request")
                self.assertEqual(result()["status"], "received")
                self.assertEqual(result()["purpose"], self.scope["purpose"])
                self.assertEqual(result()["write"], list(TEST))
            finally:
                child.stdin.close()
                child.wait(timeout=16)
            self.assertEqual(child.returncode, 0, child.stderr.read())


@unittest.skipUnless(os.environ.get("THINKRELAY_TEST_BWRAP") == "1", "needs isolated Linux namespaces")
class StageBoundary(Fixture):
    def test_local_end_to_end(self):
        target = self.build()
        for name in ("test", "experiment", "evaluation"):
            self.action("run", id=name)
            with self.assertRaisesRegex(Hold, "check_not_available"):
                self.action("run", id=name)
        review = self.action("assign", slot="reviewer")
        self.assertEqual(review["target"], target)
        self.action("review", **OBSERVED, task="review", target=target, verdict="accept")
        reply = manual.exchange(self.root, self.tp, "take", self.rid)["text"]
        report = json.loads(reply)
        self.assertEqual((report["assignments"], report["reviews"], report["verdict"]), (3, 1, "accept"))
        self.assertEqual(len(report["checks"]), 3)
        for key in ("forbidden", "private-row", "local.txt", "dirty", "hidden", "def twice"):
            self.assertNotIn(key, reply + str(review.get("sources")))
        self.assertEqual(manual.exchange(self.root, self.tp, "ack", self.rid)["status"], "collected")
        self.assertEqual(self.git("rev-parse", "HEAD").decode().strip(), self.base)
        self.assertEqual((self.root / "spec.txt").read_text(), "dirty")
        self.assertFalse((self.root / "src").exists())
        area, = (self.root / ".thinkrelay/artifacts").glob("stage-*")
        self.assertEqual(self.git("remote", cwd=area / "repo.git"), b"")

    def test_mock_gpu_yields_own_process(self):
        self.scope["checks"][0]["resource"] = "mock_gpu"
        self.build()
        seen = []
        def sensor():
            seen.append(True)
            return len(seen) == 1
        with self.assertRaisesRegex(Hold, "resource_busy_or_unknown"):
            stage.execute(self.root, self.bound, "run", self.rid, {"id": "test"}, sensor=sensor)
        self.assertEqual(len(seen), 2)
        self.assertEqual(self.action("status")["hold"], "resource_busy_or_unknown")
