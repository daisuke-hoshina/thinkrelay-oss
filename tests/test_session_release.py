"""Local-only upgrade checks with two synthetic releases and a disposable home."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import test_adapter
from test_wheel_package import make_wheel
from thinkrelay import cli, installer, manual, manual_session, release_store, session_release, session_setup
from thinkrelay.session_check import check_session
from thinkrelay.validation import Hold


class SessionRelease(test_adapter.Prepared):
    def test_legacy_manager_is_refused_before_reads_or_writes(self):
        manager = SimpleNamespace()
        for argv in (["session", "prepare"], ["session", "status"], ["connect", "register"],
                     ["mailbox", "request"]):
            with self.subTest(argv=argv), patch.dict(sys.modules, {"_manager.installer": manager}), \
                    patch.object(cli, "_read_stdin", side_effect=AssertionError), \
                    patch.object(Path, "cwd", side_effect=AssertionError), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(argv), 2)
                self.assertIn("launcher_upgrade_required", out.getvalue())
        for protocol in (0, True, 2, "1"):
            manager.CONNECTION_ROUTING = protocol
            with patch.dict(sys.modules, {"_manager.installer": manager}):
                with self.assertRaisesRegex(Hold, "launcher_unverified"):
                    session_release.require_routing()

    def test_manager_binding_categories_and_recovery_allowlist(self):
        area = self.root / ".thinkrelay"
        pinned = dict(binding=installer._binding(area), release="old")
        state = dict(active="new")
        for action in ("check", "status", "updates", "read-update", "ack-update",
                       "receive-stop", "confirm-worker", "confirm-stop"):
            self.assertEqual(installer._connection_release(
                ["session", action], state, pinned, area), "old")
        for argv in (["session", "reconnect"], ["session", "accept"], ["session", "prepare"],
                     ["session"], ["connect", "notify"], ["mailbox", "request"]):
            with self.assertRaisesRegex(release_store.Blocked, "retired_project"):
                installer._connection_release(argv, state, pinned, area)
        with self.assertRaisesRegex(release_store.Blocked, "project_binding_changed"):
            installer._connection_release(["session", "status"], state, dict(pinned, binding="bad"), area)
        with self.assertRaisesRegex(release_store.Blocked, "setup_required"):
            installer._connection_release(["session", "prepare"], state, None, self.home / "missing")
        with self.assertRaisesRegex(release_store.Blocked, "unmanaged_project"):
            installer._connection_release(["session", "prepare"], state, None, area)

    def test_switch_and_rollback_hold_new_work_even_from_generated_relay(self):
        base = self.root.parent
        prefix = self.home / "manager"
        exe = prefix / "bin/thinkrelay"
        lib = Path(installer.__file__).parent
        env = dict(self.env, HOME=str(self.home), LANG="C.UTF-8", CODEX_THREAD_ID="fixture")
        sources = {"thinkrelay/" + path.name: path.read_bytes() for path in lib.glob("*.py")}

        def wheel(version):
            content = make_wheel(version, files=sources)
            path = base / (version + ".whl")
            path.write_bytes(content)
            return ["--wheel", path, "--sha256", release_store.digest(content)]

        def run(*args, cwd=base, code=0):
            p = subprocess.run(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                               timeout=20)
            self.assertEqual(p.returncode, code, (p.stdout[:300], p.stderr[:300]))
            self.assertEqual(p.stderr, b"")
            return json.loads(p.stdout)

        def prepare(name):
            repo = base / name
            self.git("init", "--template=", "-q", str(repo), cwd=base)
            run(exe, "setup", "--project-id", name, cwd=repo)
            result = run(exe, "session", "prepare", "--tp-approval", cwd=repo)
            self.assertEqual(result["reason"], "create")
            self.assertEqual(run(exe, "--version", cwd=repo)["connection_routing"], "scoped")
            return repo, Path(result["hub_folder"])

        def switch(op, *args):
            plan = run(exe, op, "--plan", *args)
            self.assertFalse(plan["migrate_state"])
            run(exe, op, "--approve", plan["approval"], *args)

        def held(repo, folder):
            before = (repo / ".thinkrelay/sessions/connect.json").read_bytes()
            self.assertEqual(run(exe, "session", "status", cwd=repo)["reason"], "reuse_invitation")
            for action in ("prepare", "accept", "reconnect"):
                self.assertEqual(run(exe, "session", action, cwd=repo, code=2)["reason"], "retired_project")
            self.assertEqual(run("./relay", "start", cwd=folder, code=2)["reason"], "retired_project")
            self.assertEqual((repo / ".thinkrelay/sessions/connect.json").read_bytes(), before)

        env["PYTHONPATH"] = str(lib.parent)
        run(sys.executable, "-BPS", "-m", "thinkrelay", "install", "--prefix", prefix,
            *wheel("0.5.1.dev12"))
        del env["PYTHONPATH"]
        env["CLAUDE_CODE_SESSION_ID"] = "fake-hub"
        old, first = prepare("one")
        live, _ = prepare("live")
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID="fixture", CODEX_SESSION_ID="fixture"))
        folder = live / ".thinkrelay/sessions"
        data = json.loads((folder / "connect.json").read_bytes())["data"]
        invite = session_setup._invite("live", data["roles"]["thinking_partner"]["id"])
        binary = base / "claude"
        binary.symlink_to("/usr/bin/sleep")
        proc = subprocess.Popen([binary, "120"])
        self.addCleanup(proc.wait, timeout=5)
        self.addCleanup(proc.terminate)
        self.enterContext(patch.object(manual_session, "claude_parent", return_value=manual_session.process(proc.pid)))

        def hub(*args):
            return manual.participant(live, "live", invite, "fixture-room", args, io.StringIO())

        self.assertEqual(hub("start", "--tp-approval")["status"], "hub_ready")
        self.assertEqual(run(exe, "session", "accept", cwd=live)["state"], "connected")
        owner = session_setup.partner(live, "live")
        fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
        self.addCleanup(os.close, fd)
        self.enterContext(manual_session.listener(fd, "manual-" + invite + ".json"))
        self.assertEqual(check_session(live, "live")["reason"], "ready_for_approval")
        switch("upgrade", *wheel("0.5.1.dev13"))
        held(old, first)
        self.assertEqual(check_session(live, "live")["reason"], "retired_project")
        with self.assertRaisesRegex(Hold, "retired_project"):
            manual.exchange(live, owner, "request", "demo", text="synthetic")
        self.assertEqual(hub("status")["requests"], {})
        new, second = prepare("two")
        switch("rollback")
        held(new, second)
        self.assertEqual(check_session(live, "live")["reason"], "ready_for_approval")
        self.assertEqual(run(exe, "session", "prepare", cwd=old)["hub_folder"], str(first))
        self.assertEqual(run("./relay", "start", cwd=first, code=2)["reason"], "hub_process_unverified")
