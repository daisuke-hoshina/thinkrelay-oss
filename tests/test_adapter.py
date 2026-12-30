"""Project-bound CLI attempts, without inspecting any real user setting."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from thinkrelay import adapter, isolation
from thinkrelay.project import setup
from thinkrelay.validation import Hold


class Prepared(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = parent / "job"
        self.home = parent / "home"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home),
                                                  "THINKRELAY_LOGIN_SOURCE": "dedicated"}))
        self.env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        self.git("init", "--template=", "-q", str(self.root), cwd=parent)
        self.root.chmod(0o700)
        self.git("commit", "-qm", "start", "--allow-empty")
        setup(self.root, project_id="sample")
        self.config = self.root / "thinkrelay.toml"
        self.config.write_text(self.config.read_text().replace(
            'adapter = "claude-code"\nmodel = "default"',
            'adapter = "claude-code"\nmodel = "claude-sonnet-5-6"').replace('"default"', '"model-1"'))
        self.job = dict(role="implementation", task_id="write", run_id="one", prompt="private",
                        expires_at=int(time.time()) + 600)
        self.stub = self.enterContext(patch.object(isolation, "fingerprint", return_value="f" * 64))

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", "-c", "user.name=Example", "-c", "user.email=a@b.invalid",
                                        *args], cwd=cwd or self.root, env=self.env)

    def opus_configuration(self, hub_effort="high"):
        raw = self.config.read_text()
        for role in ("hub", "implementation", "test", "reviewer"):
            reviewer = role == "reviewer"
            label = "[roles." + role + "]"
            before, rest = raw.split(label)
            fields = dict(adapter="codex" if reviewer else "claude-code",
                          model="gpt-6.3-astra" if reviewer else "claude-opus-5-6",
                          minimum_observation="thread" if reviewer else "request", effort="high")
            section = "".join(f'{key} = "{value}"\n' for key, value in fields.items())
            raw = before + label + "\n" + section + "\n" + rest[rest.index("["):]
        self.config.write_text(raw + f'\n[tasks.hub]\neffort = "{hub_effort}"\n')

    def reply(self, item, prompt, check, authorize):
        authorize()
        facts = {key: item[key] for key in ("vendor", "model", "effort", "run_id")}
        return dict(session_digest="b" * 64, begin_ns=2, end_ns=3, output="answer",
                    records=[dict(facts, source="thread/start", at_ns=1),
                             dict(facts, source="thread/read", at_ns=4)])

    def call(self, exchange, **kwargs):
        plan = adapter.plan(self.root, self.job)
        with patch.object(isolation, "exchange", exchange):
            return adapter.run(self.root, self.job, plan["approval"], **kwargs)


class Invocation(Prepared):
    def test_missing_or_different_cli_stops_before_account_lookup(self):
        folder = self.home / ".local/bin"
        folder.mkdir(parents=True)
        other = self.home / "private-cli-name"
        other.touch()
        with patch.object(isolation, "_private_file") as auth:
            for key, name in (("codex", "codex"), ("claude-code", "claude")):
                with self.assertRaises(Hold) as missing:
                    isolation._runtime(key)
                self.assertEqual(missing.exception.args, ("cli_unavailable", "adapter." + key))
                (folder / name).symlink_to(other)
                with self.assertRaises(Hold) as wrong:
                    isolation._runtime(key)
                self.assertEqual(wrong.exception.args, ("unsupported_cli_target", "adapter." + key))
            auth.assert_not_called()

    def test_single_attempt_with_private_artifact(self):
        self.config.write_text(self.config.read_text() + '\n[tasks.write]\neffort="low"\n')
        plan = adapter.plan(self.root, self.job)
        self.assertNotIn("private", json.dumps(plan))
        self.assertEqual(plan["selection"], "task")
        result = self.call(self.reply)
        self.assertEqual(result["observed"]["effort"], "low")
        self.assertNotIn("answer", json.dumps(result))
        self.assertEqual(adapter.status(self.root, "one", result=True)["output"], "answer")
        with self.assertRaisesRegex(Hold, "already_reserved"):
            self.call(self.reply)

    def test_approval_binds_input_and_checkout(self):
        token = adapter.plan(self.root, self.job)["approval"]
        for key, value in (("prompt", "different"), ("task_id", "other"), ("role", "test"),
                           ("run_id", "two"), ("expires_at", self.job["expires_at"] + 1)):
            with self.subTest(key=key), self.assertRaisesRegex(Hold, "approval_mismatch"):
                adapter.run(self.root, dict(self.job, **{key: value}), token)
        self.git("commit", "--allow-empty", "-qm", "new")
        with self.assertRaisesRegex(Hold, "approval_mismatch"):
            adapter.run(self.root, self.job, token)

    def test_stop_before_receipt_blocks_payload(self):
        def exchange(item, prompt, check, authorize):
            self.assertEqual(adapter.status(self.root, "one", stop=True)["status"], "running")
            authorize()
            self.fail()
        with self.assertRaisesRegex(Hold, "run_stopped"):
            self.call(exchange)
        self.assertEqual(adapter.status(self.root, "one")["status"], "not_sent")

    def test_unknown_never_replays(self):
        def exchange(item, prompt, check, authorize):
            authorize()
            raise OSError("private")
        with self.assertRaisesRegex(Hold, "adapter_incomplete"):
            self.call(exchange)
        self.assertEqual(adapter.status(self.root, "one")["status"], "unknown")
        with self.assertRaisesRegex(Hold, "already_reserved"):
            self.call(self.reply)

    def test_configuration_changed_in_preflight(self):
        def exchange(item, prompt, check, authorize):
            self.config.write_text(self.config.read_text().replace("model-1", "model-2"))
            authorize()
        with self.assertRaisesRegex(Hold, "plan_changed"):
            self.call(exchange)

    def test_simultaneous_start(self):
        token = adapter.plan(self.root, self.job)["approval"]
        barrier = threading.Barrier(2)
        def go():
            barrier.wait(5)
            try:
                return adapter.run(self.root, self.job, token)["status"]
            except Hold as exc:
                return exc.args[0]
        with patch.object(isolation, "exchange", self.reply), ThreadPoolExecutor(2) as pool:
            tasks = [pool.submit(go) for _ in range(2)]
            self.assertCountEqual([task.result() for task in tasks], ["verified", "already_reserved"])

    def test_incomplete_proof_and_unexpected_fields_never_verified(self):
        self.call(self.reply)
        path = self.root / ".thinkrelay/sessions/run-one/proof"
        proof = json.loads(path.read_bytes())
        for bad in ({k: proof[k] for k in ("approval", "run_id", "artifact_sha256")},
                    dict(proof, secret="never print"), dict(proof, samples=[]),
                    dict(proof, observed=dict(proof["observed"], effort="low"))):
            path.write_text(json.dumps(bad))
            with self.assertRaises(Hold):
                adapter.status(self.root, "one")

    def test_observation_and_result_damage(self):
        def wrong(*args):
            reply = self.reply(*args)
            reply["records"][0]["effort"] = "low"
            return reply
        with self.assertRaises(Hold):
            self.call(wrong)
        self.job["run_id"] = "new"
        self.call(self.reply)
        (self.root / ".thinkrelay/sessions/run-new/artifact").write_text("wrong")
        with self.assertRaisesRegex(Hold, "damaged_result"):
            adapter.status(self.root, "new")

    def test_bad_capabilities_do_not_launch(self):
        for value in ('model = "default"', 'minimum_observation = "request"', 'effort = "max"'):
            self.config.write_text(self.config.read_text().split("[tasks.write]")[0]
                                   + "\n[tasks.write]\n" + value + "\n")
            with self.assertRaises(Hold):
                adapter.plan(self.root, self.job)

    def test_private_home_and_credential_selection(self):
        self.stub.side_effect = RuntimeError
        path = self.home / ".local/share/codex/0.180.0/bin/codex"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"fixture")
        path.chmod(0o700)
        (self.home / ".local/bin").mkdir()
        (self.home / ".local/bin/codex").symlink_to(path)
        login = self.home / ".codex/auth.json"
        login.parent.mkdir()
        login.write_text("sample")
        login.chmod(0o600)
        token = isolation._runtime("codex")[2]
        command = isolation._command("codex", token)
        self.assertIn("--clearenv", command)
        self.assertNotIn(str(self.root), command)
        self.assertNotIn("sample", command)
        login.chmod(0o644)
        with self.assertRaises(Hold):
            isolation._command("codex", token)

    def test_parent_child_handshake(self):
        import sys
        (self.home / ".codex").mkdir()
        (self.home / ".codex/auth.json").touch(mode=0o600)
        script = """
import sys,json
assert 'prompt' not in json.loads(sys.stdin.readline())
print('ready',flush=True)
print(json.dumps({'size':len(json.loads(sys.stdin.readline()))}))
"""
        request = adapter.plan(self.root, self.job)
        with patch.object(isolation, "_command", return_value=[sys.executable, "-IBS", "-c", script]):
            sent = []
            def authorize(handoff):
                sent.append(True)
                handoff()

            self.assertEqual(isolation.exchange(request, "x" * 65536, lambda **_: None,
                                                authorize), {"size": 65536})
            self.assertEqual(sent, [True])

    def test_failed_preflight_has_no_payload(self):
        import sys
        (self.home / ".codex").mkdir()
        (self.home / ".codex/auth.json").touch(mode=0o600)
        script = """print('{"hold":"cost_unverified"}', flush=True)"""
        request = adapter.plan(self.root, self.job)
        with patch.object(isolation, "_command", return_value=[sys.executable, "-IBS", "-c", script]):
            with self.assertRaisesRegex(Hold, "cost_unverified"):
                isolation.exchange(request, "private", lambda **_: None, self.fail)
