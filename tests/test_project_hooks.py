"""Only temporary repositories and synthetic events. Never run a registered command."""

from contextlib import chdir
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from thinkrelay import project, project_hooks as hooks
from thinkrelay.continuity import record_output
from thinkrelay.resume_demo import _event, _write
from thinkrelay.validation import Hold


class ProjectHooks(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.git("init", "--template=", "--initial-branch=main", "--object-format=sha1")
        project.setup(self.root, project_id="example")
        self.git("add", "thinkrelay.toml")
        self.git("commit", "-m", "Synthetic checkout")
        self.area = self.root / ".thinkrelay"
        self.current = dict(task_ref="T1", decision_ref="D1", decision_version=1, allowed=3,
                            revoked=False, run_version=1, used=0, completion_ref=None,
                            pending=[], context_refs=["test"])
        _write(self.area / "current.json", self.current)
        self.configs = {}
        for product in ("claude", "codex"):
            binding = dict(project_id="example", repo_id="repo", worktree_id="main",
                           session_id=f"{product}-session", product=product)
            config = dict(schema_version=1, root=str(self.root), ttl_seconds=300, sequence=1,
                          binding=binding, boundary_id="boundary-1", trigger="auto",
                          turn_id="turn-1" if product == "codex" else None)
            self.configs[product] = config
            _write(self.area / f"{product}.json", config)

    def git(self, *args):
        return subprocess.run(
            ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
             "-c", "user.name=Test", "-c", "user.email=example@example.invalid", *args],
            check=True, capture_output=True, timeout=10, umask=0o077,
            env=dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", GIT_CONFIG_GLOBAL="/dev/null",
                     GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0"))

    def plan(self, product="codex"):
        return hooks.plan(self.root, product=product, config=f".thinkrelay/{product}.json")

    def apply(self, product="codex", approval=None):
        return hooks.apply(self.root, product=product, config=f".thinkrelay/{product}.json",
                           approval=approval or self.plan(product)["approval"])

    def event(self, route, stage, **updates):
        incoming = _event(self.configs[route], stage)
        incoming.pop("product")
        incoming.update(updates)
        return hooks.handle(self.root, product=route, stage=stage, event=incoming)

    def test_approval_lifecycle_and_archive(self):
        from thinkrelay.project_doctor import diagnose_project
        self.assertFalse(hooks.only_managed(self.root))
        self.assertEqual(hooks.status(self.root, product="codex")["status"], "absent")
        plan = self.plan()
        self.assertEqual(plan["status"], "plan")
        self.assertEqual(plan, self.plan())
        self.assertEqual(plan["path"], ".codex/hooks.json")
        self.assertEqual(plan["hooks"]["SessionStart"][0]["matcher"], "compact")
        self.assertFalse(plan["launch_authorized"])
        with self.assertRaises(Hold):
            self.apply(approval="0" * 64)
        self.assertFalse((self.root / ".codex").exists())
        self.assertEqual(list((self.area / "state").iterdir()), [])
        self.assertEqual(self.apply(approval=plan["approval"])["status"], "active")
        target = self.root / plan["path"]
        raw = target.read_bytes()
        self.assertEqual(json.loads(raw), {"hooks": plan["hooks"]})
        self.assertTrue(hooks.only_managed(self.root))
        self.assertEqual(diagnose_project(self.root)["status"], "clear")
        with self.assertRaises(Hold):
            self.apply(approval=plan["approval"])
        self.assertEqual(hooks.disable(self.root, product="codex")["status"], "disabled")
        self.assertFalse(target.exists())
        self.assertEqual((self.area / "state/hooks-codex-1/retired").read_bytes(), raw)
        self.assertFalse(hooks.only_managed(self.root))
        self.assertEqual(hooks.status(self.root, product="codex")["status"], "disabled")
        with self.assertRaises(Hold):
            self.apply(approval=plan["approval"])
        self.apply()
        self.assertTrue(hooks.only_managed(self.root))

    def test_both_products_reconcile_with_current_limits_and_revocation(self):
        from thinkrelay.observer import snapshot
        for product in self.configs:
            self.apply(product)
            result, _ = self.event(product, "pre")
            self.assertEqual(result["status"], "saved")
        for index, product in enumerate(self.configs):
            _write(self.area / "current.json", dict(
                self.current, run_version=2, used=2, completion_ref="result",
                revoked=bool(index), decision_version=2))
            self.assertFalse(self.event(product, "post")[0]["notify"])
            result, context = self.event(product, "resume")
            self.assertTrue(result["notify"])
            hint = next(row for row in snapshot(self.root)["compact"] if row["product"] == product)
            self.assertEqual((hint["stage"], hint["status"]), ("resume", result["status"]))
            self.assertEqual(result["current"]["remaining"], 0 if index else 1)
            self.assertEqual(result["execution_candidates"], [])
            record_output(**context)
            self.assertFalse(self.event(product, "resume")[0]["notify"])
            hooks.disable(self.root, product=product)
            with self.assertRaises(Hold):
                self.event(product, "resume")
            self.assertEqual(hooks.only_managed(self.root), not index)

    def test_stale_plan_changed_boundary_and_stop(self):
        approval = self.plan()["approval"]
        config = self.configs["codex"]
        config.update(sequence=2, boundary_id="boundary-2")
        _write(self.area / "codex.json", config)
        with self.assertRaises(Hold):
            self.apply(approval=approval)
        self.apply()
        _write(self.area / "codex.json", dict(config, sequence=3, boundary_id="boundary-3"))
        self.assertFalse(hooks.only_managed(self.root))
        with self.assertRaises(Hold):
            self.event("codex", "pre")
        hooks.disable(self.root, product="codex")
        self.apply()
        (self.area / "state/STOP").touch(mode=0o600)
        self.assertFalse(hooks.only_managed(self.root))
        with self.assertRaises(Hold):
            self.plan("claude")
        with self.assertRaises(Hold):
            self.event("codex", "pre")
        self.assertEqual(hooks.disable(self.root, product="codex")["status"], "disabled")

    def test_wrong_project_product_path_or_binding_is_refused(self):
        with self.assertRaises(Hold):
            hooks.plan(self.root, product="claude", config=".thinkrelay/codex.json")
        with self.assertRaises(Hold):
            hooks.plan(self.root, product="unknown", config=".thinkrelay/codex.json")
        for path in ("codex.json", ".thinkrelay/current.json", ".thinkrelay/../codex.json"):
            with self.subTest(path=path), self.assertRaises(Hold):
                hooks.plan(self.root, product="codex", config=path)
        other = self.configs["claude"]
        other["binding"]["project_id"] = "other"
        _write(self.area / "claude.json", other)
        with self.assertRaises(Hold):
            self.plan("claude")
        self.apply()
        for changes in (dict(product="claude"), dict(session_id="another"), dict(cwd="/"),
                        dict(source="startup"), dict(parent_session_id="parent"),
                        dict(hook_event_name="PreToolUse"), dict(boundary_id="wrong"),
                        dict(turn_id="turn-2")):
            with self.subTest(changes=changes), self.assertRaises(Hold):
                self.event("codex", "resume", **changes)
        with self.assertRaises(Hold):
            self.event("codex", "pre", turn_id="turn-2")
        self.assertEqual(list((self.area / "continuity").iterdir()), [])

    def test_existing_or_new_foreign_settings_are_never_adopted(self):
        plan = self.plan()
        folder = self.root / ".claude"
        folder.mkdir(mode=0o700)
        foreign = folder / "settings.json"
        _write(foreign, {})
        with self.assertRaises(Hold):
            self.apply(approval=plan["approval"])
        self.assertEqual(json.loads(foreign.read_bytes()), {})
        self.assertFalse(hooks.only_managed(self.root))
        self.assertFalse((self.root / plan["path"]).exists())

    def test_foreign_symlink_or_edited_file_never_counts_as_managed(self):
        self.apply()
        folder = self.root / ".codex"
        (folder / "config.toml").symlink_to(self.root / "missing")
        self.assertFalse(hooks.only_managed(self.root))
        with self.assertRaises(Hold):
            self.event("codex", "pre")
        target = folder / "hooks.json"
        _write(target, {"hooks": {"SessionStart": []}})
        with self.assertRaises(Hold):
            hooks.disable(self.root, product="codex")
        self.assertTrue(target.exists())

    def test_active_file_replaced_with_same_bytes_is_not_ours(self):
        path = self.root / self.apply()["path"]
        raw = path.read_bytes()
        path.rename(path.with_name("original"))
        path.write_bytes(raw)
        path.chmod(0o600)
        self.assertFalse(hooks.only_managed(self.root))
        with self.assertRaises(Hold):
            hooks.disable(self.root, product="codex")
        self.assertEqual(path.read_bytes(), raw)

    def test_interrupted_application_is_not_valid_even_with_another_active_product(self):
        self.apply("claude")
        original = project._create

        def interrupt(parent, name, data):
            if name == "active":
                raise OSError
            return original(parent, name, data)

        with patch.object(project, "_create", interrupt), self.assertRaises(Hold):
            self.apply()
        self.assertTrue((self.root / ".codex/hooks.json").exists())
        self.assertFalse(hooks.only_managed(self.root))
        with self.assertRaises(Hold):
            self.event("claude", "pre")

    def test_interrupted_retirement_is_not_valid(self):
        self.apply()
        self.apply("claude")
        with patch.object(project, "_create", side_effect=OSError), self.assertRaises(Hold):
            hooks.disable(self.root, product="codex")
        self.assertFalse((self.root / ".codex/hooks.json").exists())
        self.assertFalse(hooks.only_managed(self.root))
        with self.assertRaises(Hold):
            hooks.status(self.root, product="codex")

    def test_archive_collision_does_not_overwrite(self):
        path = self.root / self.apply()["path"]
        raw = path.read_bytes()
        archive = self.area / "state/hooks-codex-1/retired"
        original = hooks._retire

        def collision(target, name, history):
            archive.write_bytes(b"prior")
            original(target, name, history)

        with patch.object(hooks, "_retire", collision), self.assertRaises(Hold):
            hooks.disable(self.root, product="codex")
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(archive.read_bytes(), b"prior")
        self.assertFalse(hooks.only_managed(self.root))

    def test_tracked_registration_cannot_be_moved(self):
        path = self.root / self.apply()["path"]
        self.git("add", ".codex/hooks.json")
        self.assertFalse(hooks.only_managed(self.root))
        with self.assertRaises(Hold):
            hooks.disable(self.root, product="codex")
        self.assertTrue(path.exists())

    def test_project_directory_moved(self):
        self.apply()
        with tempfile.TemporaryDirectory(dir=self.root) as nested:
            # A checkout cannot acquire an existing registration by copying just the marker.
            path = Path(nested)
            self.assertFalse(hooks.only_managed(path))
        os.rename(self.area / "state", self.area / "old-state")
        (self.area / "state").mkdir(mode=0o700)
        self.assertFalse(hooks.only_managed(self.root))

    def test_registered_recovery_after_restart_needs_independent_boundary(self):
        import sys
        self.apply()
        self.event("codex", "pre")
        self.event("codex", "post")
        _write(self.area / "current.json", dict(self.current, decision_version=2, revoked=True,
                                                run_version=2, used=1, pending=["next"]))
        event = _event(self.configs["codex"], "unattended")

        def recover(body, expected=2):
            proc = subprocess.run(
                [sys.executable, "-BPS", "-m", "thinkrelay", "hooks", "handle", "--product",
                 "codex", "--stage", "unattended"], cwd=self.root, timeout=20,
                env=dict(PATH="/usr/bin:/bin", LANG="C.UTF-8",
                         PYTHONPATH=str(Path(project.__file__).resolve().parents[1])),
                input=json.dumps(body).encode(), capture_output=True)
            self.assertEqual(proc.returncode, expected, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["execution_candidates"], [])
            if expected:
                self.assertFalse(report["notify"])
            return report

        self.assertEqual(recover(event)["reason"], "boundary_mismatch")
        event.update(turn_id="turn-1")
        for key in ("boundary_id", "turn_id", "session_id", "hook_event_name"):
            recover(dict(event, **{key: "other"}))
        result = recover(event, 0)
        self.assertTrue(result["notify"])
        self.assertEqual(result["current"]["remaining"], 0)
        self.assertEqual(result["current"]["pending"], ["next"])
        self.assertFalse(recover(event, 0)["notify"])
        self.assertFalse(self.event("codex", "resume")[0]["notify"])
        hooks.disable(self.root, product="codex")
        self.assertEqual(recover(event)["reason"], "hook_not_registered")

    def test_cli_handles_only_the_registered_product(self):
        import sys
        def cli(*args, body=None):
            proc = subprocess.run([sys.executable, "-BPS", "-m", "thinkrelay", "hooks", *args],
                                  cwd=self.root, input=json.dumps(body).encode(), timeout=20,
                                  capture_output=True, env=dict(PATH="/usr/bin:/bin", LANG="C.UTF-8",
                                  PYTHONPATH=str(Path(project.__file__).resolve().parents[1])))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)
        for product in ("claude", "codex"):
            args = ("--product", product)
            config = ("--config", ".thinkrelay/" + product + ".json")
            plan = cli("plan", *args, *config)
            cli("apply", *args, *config, "--approve", plan["approval"])
            self.assertEqual(cli("status", *args)["status"], "active")
            for stage in ("pre", "post", "resume"):
                if stage == "post":
                    self.current.update(revoked=True, decision_version=2)
                    _write(self.area / "current.json", self.current)
                event = _event(self.configs[product], stage)
                event.pop("product")
                result = cli("handle", *args, "--stage", stage, body=event)
            self.assertIn("revoked True", result["hookSpecificOutput"]["additionalContext"])
            self.assertEqual(cli("disable", *args)["status"], "disabled")

    def automatic(self, *, dynamic=True):
        config = self.configs["codex"]
        if dynamic:
            config["turn_id"] = None
        _write(self.area / "codex.json", config)
        args = dict(product="codex", config=".thinkrelay/codex.json", auto_resume=True)
        plan = hooks.plan(self.root, **args)
        self.assertEqual(plan["hooks"]["SessionStart"][0]["matcher"], "^(compact|resume)$")
        self.assertEqual(set(plan["hooks"]), {"SessionStart", "PreCompact", "PostCompact"})
        hooks.apply(self.root, **args, approval=plan["approval"])
        self.assertTrue(hooks.only_managed(self.root))

    @staticmethod
    def notifications(turn="turn-1", session="codex-session"):
        return [
            dict(method="turn/started", params=dict(threadId=session,
                 turn=dict(id=turn, status="inProgress"))),
            dict(method="hook/started", params=dict(threadId=session, turnId=turn,
                 run=dict(eventName="preCompact", status="running", source="project",
                          handlerType="command"))),
            dict(method="turn/completed", params=dict(threadId=session,
                 turn=dict(id=turn, status="completed"))),
        ]

    def observe(self, packets):
        from io import BytesIO
        from thinkrelay.codex_recovery import watch
        raw = b"".join(json.dumps(obj).encode() + b"\n" for obj in packets)
        return watch(self.root, BytesIO(raw))

    def test_recovery_requires_explicit_codex_approval(self):
        plan = self.plan()
        args = dict(config=".thinkrelay/codex.json", product="codex", auto_resume=True)
        with self.assertRaisesRegex(Hold, "approval_mismatch"):
            hooks.apply(self.root, **args, approval=plan["approval"])
        with self.assertRaisesRegex(Hold, "unsupported_recovery"):
            hooks.plan(self.root, product="claude", config=".thinkrelay/claude.json", auto_resume=True)
        self.apply()
        self.event("codex", "pre")
        self.event("codex", "post")
        with self.assertRaisesRegex(Hold, "invalid_resume_source"):
            self.event("codex", "resume", source="resume")
        with self.assertRaisesRegex(Hold, "automatic_recovery_disabled"):
            self.observe(self.notifications())
        self.assertTrue(self.event("codex", "resume")[0]["notify"])

    def test_observer_is_independent_of_hook_event(self):
        from thinkrelay import codex_recovery, resume_cli
        self.automatic()
        with self.assertRaisesRegex(Hold, "invalid_turn"):
            resume_cli._trusted(self.root, ".thinkrelay/codex.json")
        with patch.object(codex_recovery, "_WAIT", 0):
            with self.assertRaisesRegex(Hold, "turn_unconfirmed"):
                self.event("codex", "pre", turn_id="turn-1")
        idle, _ = self.event("codex", "resume", source="resume")
        self.assertEqual(idle, dict(status="idle", reason="no_pending_compact",
                                    notify=False, execution_candidates=[]))
        self.assertEqual(self.observe(self.notifications(session="other"))["status"], "idle")
        self.assertEqual(self.observe([_event(self.configs["codex"], "pre")])["status"], "idle")
        self.assertFalse(list((self.area / "state").glob("codex-turn-*")))
        self.assertFalse(list((self.area / "continuity").iterdir()))

    def test_observer_refuses_invalid_sequences_and_private_content(self):
        from io import BytesIO
        from thinkrelay import codex_recovery
        self.automatic()
        start, pre, end = self.notifications()
        for stream in ([pre], [start, end, pre], [dict(start, id=1), pre],
                       [start, self.notifications(turn="other")[1]]):
            with self.assertRaises(Hold):
                self.observe(stream)
        for key in ("source", "handlerType", "status"):
            batch = self.notifications()
            batch[1]["params"]["run"][key] = "private"
            with self.assertRaisesRegex(Hold, "unverified_compact_turn"):
                self.observe(batch)
        for raw in (b'{"method": "private"}', b'{"method":1,"method":2}\n',
                    b"x" * (codex_recovery._LIMIT + 1) + b"\n"):
            with self.assertRaises(Hold) as error:
                codex_recovery.watch(self.root, BytesIO(raw))
            self.assertNotIn("private", str(error.exception))
        self.assertFalse(list((self.area / "state").glob("codex-turn-*")))
        start["params"]["turn"]["items"] = ["secret"]
        report = self.observe([start, pre, end])
        self.assertEqual(report, dict(status="bound", launch_authorized=False))
        self.assertNotIn(b"secret", (self.area / "state/codex-turn-1").read_bytes())

    def test_post_and_current_binding_required_across_restarts(self):
        self.automatic()
        self.observe(self.notifications())
        self.event("codex", "pre", turn_id="turn-1")
        early = self.event("codex", "resume", source="resume")[0]
        self.assertEqual(early["reason"], "post_unconfirmed")
        self.assertFalse(early["notify"])
        self.event("codex", "post", turn_id="turn-1")
        for bad in (dict(session_id="other"), dict(turn_id="other"), dict(source="startup"),
                    dict(agent_id="child"), dict(boundary_id="wrong"), dict(product="claude")):
            with self.assertRaises(Hold):
                self.event("codex", "resume", **{"source": "resume", **bad})
        _write(self.area / "current.json", dict(self.current, decision_version=2, revoked=True,
                                                run_version=2, used=1, pending=["later"]))
        result, context = self.event("codex", "resume", source="resume")
        self.assertTrue(result["notify"])
        self.assertEqual(result["current"]["remaining"], 0)
        self.assertEqual(result["current"]["pending"], ["later"])
        self.assertEqual(result["execution_candidates"], [])
        # Even a crash before output acknowledgement must not repeat the notice.
        for source in ("compact", "resume"):
            self.assertFalse(self.event("codex", "resume", source=source)[0]["notify"])
        self.assertFalse(self.event("codex", "unattended", turn_id="turn-1")[0]["notify"])
        record_output(**context)
        self.assertEqual(hooks.disable(self.root, product="codex")["status"], "disabled")

    def test_stopped_disabled_or_replaced_registration_cannot_recover(self):
        self.automatic()
        self.observe(self.notifications())
        self.event("codex", "pre", turn_id="turn-1")
        self.event("codex", "post", turn_id="turn-1")
        hooks.disable(self.root, product="codex")
        with self.assertRaises(Hold):
            self.event("codex", "resume", source="resume")
        self.automatic()
        with self.assertRaisesRegex(Hold, "turn_unconfirmed"):
            self.event("codex", "resume", source="resume")
        self.observe(self.notifications())
        result = self.event("codex", "resume", source="resume")[0]
        self.assertFalse(result["notify"])
        self.assertEqual(result["reason"], "registration_mismatch")
        (self.area / "state/STOP").touch(mode=0o600)
        with self.assertRaisesRegex(Hold, "project_stopped"):
            self.event("codex", "resume", source="resume")
        with self.assertRaisesRegex(Hold, "project_stopped"):
            self.observe(self.notifications())

    def test_turn_record_damage_or_conflict_is_not_repaired(self):
        self.automatic()
        for _ in range(2):
            self.assertEqual(self.observe(self.notifications())["status"], "bound")
        path = self.area / "state/codex-turn-1"
        raw = path.read_bytes()
        for altered in (b"", raw.replace(b"turn-1", b"turn-2")):
            path.write_bytes(altered)
            with self.assertRaises(Hold):
                self.event("codex", "pre", turn_id="turn-1")
            with self.assertRaises(Hold):
                self.observe(self.notifications())
            self.assertEqual(path.read_bytes(), altered)
        path.write_bytes(raw)
        self.event("codex", "pre", turn_id="turn-1")
        self.event("codex", "post", turn_id="turn-1")
        with self.assertRaisesRegex(Hold, "turn_conflict"):
            self.observe(self.notifications(turn="later"))
        with self.assertRaisesRegex(Hold, "turn_conflict"):
            self.event("codex", "resume", source="resume")
        self.assertEqual(raw, path.read_bytes())

    def test_fixed_turn_is_not_rebound_to_a_new_compression(self):
        self.automatic(dynamic=False)
        self.assertEqual(self.event("codex", "resume", source="resume")[0]["status"], "idle")
        with self.assertRaisesRegex(Hold, "fixed_turn"):
            self.observe(self.notifications())
        self.event("codex", "pre")
        self.event("codex", "post")
        with self.assertRaisesRegex(Hold, "turn_conflict"):
            self.event("codex", "pre", turn_id="later")
        with self.assertRaisesRegex(Hold, "turn_conflict"):
            self.event("codex", "resume", source="resume")

    def test_two_resume_sources_deliver_one_notice_under_contention(self):
        from concurrent.futures import ThreadPoolExecutor
        from thinkrelay.continuity import audit
        self.automatic()
        self.observe(self.notifications())
        self.event("codex", "pre", turn_id="turn-1")
        self.event("codex", "post", turn_id="turn-1")
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(self.event, "codex", "resume", source=source)
                    for source in ("compact", "resume")]
            replies = [job.result(timeout=15) for job in jobs]
        self.assertEqual(sum(result["notify"] for result, _ in replies), 1)
        self.assertTrue(all(result["execution_candidates"] == [] for result, _ in replies))
        history = [e for e in audit(**replies[0][1]) if e["stage"] == "resume"]
        self.assertEqual(sorted(e["source"] for e in history), ["compact", "resume"])
        self.assertEqual(sum(e["generated"] for e in history), 1)

    def test_watcher_rechecks_approval_after_blocking_read(self):
        from thinkrelay.codex_recovery import watch
        self.automatic()
        reader = self
        start, pre, _ = self.notifications()

        class Feed:
            closed = False

            def readline(self, limit):
                if self.closed:
                    hooks.disable(reader.root, product="codex")
                    reader.automatic()
                    return json.dumps(pre).encode() + b"\n"
                self.closed = True
                return json.dumps(start).encode() + b"\n"

        with self.assertRaisesRegex(Hold, "hook_config_changed"):
            watch(self.root, Feed())
        self.assertFalse(list((self.area / "state").glob("codex-turn-*")))

    def test_auto_resume_rejects_post_after_an_inconsistent_decision(self):
        self.automatic(dynamic=False)
        self.event("codex", "pre")
        _write(self.area / "current.json", dict(self.current, revoked=True))
        post = self.event("codex", "post")[0]
        self.assertEqual(post["reason"], "version_conflict")
        _write(self.area / "current.json", dict(self.current, decision_version=2, revoked=True))
        result = self.event("codex", "resume", source="resume")[0]
        self.assertFalse(result["notify"])
        self.assertEqual(result["reason"], "post_unconfirmed")

    def test_orphan_post_invalidates_earlier_verified_pair(self):
        for dynamic in (True, False):
            with self.subTest(dynamic=dynamic):
                self.configs["codex"].update(boundary_id="pair-" + str(dynamic),
                                              sequence=1 if dynamic else 2, turn_id="turn-1")
                self.automatic(dynamic=dynamic)
                if dynamic:
                    self.observe(self.notifications())
                self.event("codex", "pre", turn_id="turn-1")
                self.event("codex", "post", turn_id="turn-1")
                with self.assertRaisesRegex(Hold, "turn_conflict"):
                    self.event("codex", "post", turn_id="turn-2")
                for source in ("compact", "resume"):
                    with self.assertRaisesRegex(Hold, "turn_conflict"):
                        self.event("codex", "resume", source=source)
                hooks.disable(self.root, product="codex")

    def test_missing_turn_after_a_saved_pair_is_not_idle(self):
        self.automatic()
        self.observe(self.notifications())
        self.event("codex", "pre", turn_id="turn-1")
        self.event("codex", "post", turn_id="turn-1")
        path = self.area / "state/codex-turn-1"
        path.rename(self.area / "state/damaged-turn")
        with self.assertRaisesRegex(Hold, "turn_unconfirmed"):
            self.event("codex", "resume", source="resume")
