"""Exercise the real managed command against small, fully offline distributions."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import thinkrelay
from thinkrelay import installer, release_store as store
from test_wheel_package import make_wheel


_FIXTURE = b'''
import json, sys
from pathlib import Path

def main():
    args = sys.argv[1:]
    area = Path(".thinkrelay")
    if args[0] == "setup" and "--plan" not in args and not area.exists():
        area.mkdir(mode=0o700)
        (area / "binding.json").write_bytes(b"example")
        print(json.dumps({"loaded": "VERSION", "status": "created", "changes": [".thinkrelay"],
                          "launch_authorized": False}))
        return 0
    print(json.dumps({"loaded": "VERSION", "action": args}))
    return 0
'''


class Installer(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))).resolve()
        self.home = self.base / "home"
        self.home.mkdir(mode=0o700)
        self.prefix = self.home / ".thinkrelay-cli"
        self.exe = self.prefix / "bin/thinkrelay"
        self.env = dict(HOME=str(self.home), PATH="/usr/bin:/bin", LANG="C.UTF-8",
                        PYTHONPATH=str(Path(thinkrelay.__file__).resolve().parents[1]))
        self.old = self.wheel("0.5.1.dev1")
        self.new = self.wheel("0.5.1.dev2")
        self.initial = [sys.executable, "-BPS", "-m", "thinkrelay", "install"]
        self.launch(*self.initial, *self.old)

    def wheel(self, version, cli=None):
        files = {"thinkrelay/" + name + ".py": b"" for name in store.REQUIRED}
        files["thinkrelay/cli.py"] = cli or _FIXTURE.replace(b"VERSION", version.encode())
        data = make_wheel(version, files=files)
        path = self.base / (version + ".whl")
        path.write_bytes(data)
        return ["--wheel", str(path), "--sha256", store.digest(data)]

    def launch(self, *args, code=0, cwd=None):
        proc = subprocess.run(args, cwd=cwd or self.base, env=self.env, input=b"",
                              capture_output=True, timeout=20, umask=0o077)
        self.assertEqual(proc.returncode, code, (proc.stdout, proc.stderr))
        self.assertEqual(proc.stderr, b"")
        report = json.loads(proc.stdout)
        if code:
            self.assertEqual(report["decision"], "hold")
            self.assertNotIn(os.fsencode(self.base), proc.stdout)
        return report

    def cli(self, *args, **kwargs):
        return self.launch(self.exe, *args, **kwargs)

    def change(self, *args):
        plan = self.cli(*args, "--plan")
        self.assertFalse(plan["migrate_state"])
        return self.cli(*args, "--approve", plan["approval"])

    def snapshot(self):
        return {p.relative_to(self.prefix): (p.stat().st_mode, p.stat().st_mtime_ns,
                                            p.read_bytes() if p.is_file() else None)
                for p in self.prefix.rglob("*")}

    def test_build_single_file_plan_install_without_pip(self):
        bundle = self.base / "offline.pyz"
        report = self.launch(*self.initial, *self.new, "--bundle", bundle)
        self.assertEqual(report["installer_sha256"], store.digest(bundle.read_bytes()))
        root = self.home / "second root"
        cmd = [sys.executable, "-IBS", bundle, "--prefix", root]
        self.assertEqual(self.launch(*cmd, "--plan")["status"], "plan")
        self.assertFalse(root.exists())
        self.assertEqual(self.launch(*cmd)["status"], "installed")
        exe = root / "bin/thinkrelay"
        self.assertEqual(self.launch(exe, "example")["loaded"], "0.5.1.dev2")
        self.assertEqual(exe.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.launch(*cmd, code=2)["reason"], "new_prefix_required")

    def test_read_only_plans_and_approval_scope(self):
        snapshot = self.snapshot()
        self.assertEqual(self.cli("upgrade", "--check")["status"], "verified")
        self.assertEqual(self.cli("upgrade", "--check", *self.old)["status"], "current")
        self.assertEqual(self.cli("upgrade", "--check", *self.new)["status"], "compatible")
        token = self.cli("upgrade", "--plan", *self.new)["approval"]
        other = self.wheel("0.5.1.dev3")
        self.assertEqual(self.cli("upgrade", *other, "--approve", token, code=2)["reason"],
                         "approval_mismatch")
        self.cli("upgrade", *self.new, "--plan", "--check", code=2)
        self.cli("upgrade", *self.new, "--plan", "--plan", code=2)
        self.cli("upgrade", *self.new, "--plan", "--wheel", self.new[1], code=2)
        self.cli("upgrade", *self.new, code=2)
        self.cli("upgrade", "--plan", code=2)
        self.cli("rollback", "--plan", code=2)
        self.assertEqual(snapshot, self.snapshot())

    def test_upgrade_then_rollback_cannot_replay_plan(self):
        token = self.cli("upgrade", "--plan", *self.new)["approval"]
        self.assertEqual(self.change("upgrade", *self.new)["status"], "upgraded")
        self.assertEqual(self.cli("example")["loaded"], "0.5.1.dev2")
        self.cli("upgrade", "--plan", *self.old, code=2)
        self.assertEqual(self.change("rollback")["status"], "rolled_back")
        self.assertEqual(self.cli("example")["loaded"], "0.5.1.dev1")
        self.cli("rollback", "--plan", code=2)
        self.assertEqual(self.cli("upgrade", *self.new, "--approve", token, code=2)["reason"],
                         "approval_mismatch")
        self.assertEqual(self.cli("--version")["current"]["sha256"], self.old[-1])

    def test_stable_cutover_keeps_three_project_pins_and_refuses_stale_approval(self):
        # Exercise version ordering with synthetic wheels, without publishing a release.
        versions = ("1.0.0.dev1", "1.0.0b1", "1.0.0")
        releases = [self.wheel(v) for v in versions]
        projects = []
        for version, wheel in zip(versions, releases):
            self.assertEqual(self.cli("upgrade", "--check", *wheel)["status"], "compatible")
            plan = self.cli("upgrade", "--plan", *wheel)
            self.assertFalse(plan["migrate_state"])
            self.cli("upgrade", *wheel, "--approve", plan["approval"])
            project = self.base / version
            project.mkdir()
            self.assertEqual(self.cli("setup", cwd=project)["loaded"], version)
            (project / ".thinkrelay/unknown").write_text(version)
            projects.append(project)

        self.assertEqual(self.change("rollback")["status"], "rolled_back")
        # The same candidate and stable wheel are present, but the generation changed.
        self.assertEqual(self.cli("upgrade", *releases[-1], "--approve", plan["approval"],
                                  code=2)["reason"], "approval_mismatch")
        for project, version, wheel in zip(projects, versions, releases):
            shown = self.cli("--version", cwd=project)
            self.assertEqual(shown["current"]["version"], versions[1])
            self.assertEqual(shown["project"], dict(version=version, sha256=wheel[-1]))
            self.assertEqual(self.cli("hub", "status", cwd=project)["loaded"], version)
            self.assertEqual(self.cli("watch", "--once", cwd=project)["loaded"], version)
            self.assertEqual((project / ".thinkrelay/unknown").read_text(), version)
            if version != versions[1]:
                self.assertEqual(self.cli("hub", "run", cwd=project, code=2)["reason"], "retired_project")

    def test_beta_order_and_nested_license_integrity(self):
        versions = ["0.5.1.dev14", "1.0.0.dev99", "1.0.0b1", "1.0.0b2", "1.0.0b10", "1.0.0"]
        self.assertEqual(sorted(reversed(versions), key=store.version_key), versions)
        self.change("upgrade", *self.wheel("1.0.0b1"))
        self.assertEqual(self.cli("upgrade", "--check")["status"], "verified")
        license_file, = self.prefix.glob("releases/*/*.dist-info/licenses/LICENSE")
        extra = license_file.with_name("extra")
        extra.write_bytes(b"not in wheel")
        self.assertEqual(self.cli("upgrade", "--check", code=2)["reason"], "release_changed")
        extra.unlink()
        license_file.write_bytes(b"wrong")
        self.assertEqual(self.cli("upgrade", "--check", code=2)["reason"], "release_changed")

    def test_old_requests_remain_bound_and_new_work_uses_new_release(self):
        project = self.base / "first"
        project.mkdir()
        next_project = self.base / "second"
        next_project.mkdir()
        self.cli("setup", "--plan", cwd=project)
        self.assertFalse((project / ".thinkrelay").exists())
        old_token = self.cli("upgrade", "--plan", *self.new)["approval"]
        self.cli("setup", cwd=project)
        proof = project / ".thinkrelay/unknown"
        proof.write_bytes(b"uncollected")
        self.cli("upgrade", *self.new, "--approve", old_token, code=2)
        self.change("upgrade", *self.new)
        self.assertEqual(self.cli("--version", cwd=project)["project"]["version"], "0.5.1.dev1")
        self.assertEqual(self.cli("setup", cwd=next_project)["loaded"], "0.5.1.dev2")
        for cmd in (("adapter", "run"), ("hub", "run"), ("hooks", "apply"),
                    ("mailbox", "request"), ("mailbox", "take"), ("connect", "register"),
                    ("session", "prepare"), ("session", "accept"), ("session", "reconnect")):
            self.assertEqual(self.cli(*cmd, cwd=project, code=2)["reason"], "retired_project")
        for cmd in (("adapter", "stop"), ("hub", "resume"), ("hub", "status"), ("hooks", "handle"),
                    ("mailbox", "status"), ("mailbox", "stop"), ("connect", "revoke"),
                    ("session", "check"), ("session", "status")):
            self.assertEqual(self.cli(*cmd, cwd=project)["loaded"], "0.5.1.dev1")
        self.change("rollback")
        self.assertEqual(self.cli("hub", "status", cwd=next_project)["loaded"], "0.5.1.dev2")
        self.cli("hub", "run", cwd=next_project, code=2)
        self.assertEqual(proof.read_bytes(), b"uncollected")

    def test_unmanaged_and_modified_binding_are_not_adopted(self):
        self.cli("setup")
        area = self.base / ".thinkrelay"
        (area / "binding.json").write_bytes(b"changed")
        self.assertEqual(self.cli("hub", "status", code=2)["reason"], "project_binding_changed")
        elsewhere = self.base / "different"
        elsewhere.mkdir()
        area.rename(elsewhere / ".thinkrelay")
        self.assertEqual(self.cli("setup", cwd=elsewhere, code=2)["reason"], "unmanaged_project")

    def test_other_installer_won_the_setup_race(self):
        state = store.load(self.prefix)
        location = store.digest(os.fsencode(self.base))
        area = self.base / ".thinkrelay"

        def delayed_setup():
            # A second installer's setup completes between our check and the CLI lock.
            self.cli("setup")
            print(json.dumps({"status": "ready", "changes": [], "launch_authorized": False}))
            return 0

        with self.assertRaisesRegex(store.Blocked, "project_registration_conflict"):
            installer._register(delayed_setup, self.prefix, state, location, area)
        self.assertEqual(state["projects"], {})
        self.assertEqual(len(store.load(self.prefix)["projects"]), 1)

    def test_save_failure_after_setup_prints_only_hold(self):
        state = store.load(self.prefix)
        area = self.base / ".thinkrelay"

        def create():
            area.mkdir(mode=0o700)
            store.create(area / "binding.json", b"example")
            print(json.dumps(dict(status="created", changes=[".thinkrelay"], launch_authorized=False)))
            return 0

        with patch.object(store, "save", side_effect=OSError), redirect_stdout(io.StringIO()) as out:
            code = installer._run(installer._register, create, self.prefix, state, "0"*64, area)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue()), dict(decision="hold", reason="registration_incomplete"))
        self.assertEqual(store.load(self.prefix)["projects"], {})
        self.cli("setup", code=2)

    def test_late_imports_are_required(self):
        for module in ("project_hooks", "resume_cli", "project_doctor"):
            files = {"thinkrelay/" + name + ".py": b"" for name in store.REQUIRED - {module}}
            data = make_wheel(files=files)
            with self.assertRaisesRegex(store.Blocked, "incompatible_wheel"):
                store.unpack(data, store.digest(data))

    def test_same_number_different_content_after_rollback(self):
        self.change("upgrade", *self.new)
        self.change("rollback")
        other = self.wheel("0.5.1.dev2", _FIXTURE + b"# changed")
        self.assertEqual(self.cli("upgrade", "--plan", *other, code=2)["reason"],
                         "version_digest_conflict")

    def test_bad_input_and_hash_change_do_not_write(self):
        before = self.snapshot()
        for suffix in ([], self.old[:2], self.old[2:], self.wheel("0.4.0"), self.wheel("2.0.0")):
            self.cli("upgrade", "--plan", *suffix, code=2)
        token = self.cli("upgrade", "--plan", *self.new)["approval"]
        Path(self.new[1]).write_bytes(b"wrong")
        self.assertEqual(self.cli("upgrade", *self.new, "--approve", token, code=2)["reason"],
                         "wheel_digest_mismatch")
        self.assertEqual(before, self.snapshot())

    def test_failed_probe_does_not_switch(self):
        bad = self.wheel("0.6.0", b'raise RuntimeError("secret")')
        token = self.cli("upgrade", "--plan", *bad)["approval"]
        self.assertEqual(self.cli("upgrade", *bad, "--approve", token, code=2)["reason"],
                         "release_probe_failed")
        self.assertEqual(self.cli("example")["loaded"], "0.5.1.dev1")
        self.assertEqual(self.cli("rollback", "--plan", code=2)["reason"], "rollback_unavailable")

    def test_interrupted_switch_keeps_last_valid_selection(self):
        token = self.cli("upgrade", "--plan", *self.new)["approval"]
        with patch.object(store.os, "replace", side_effect=OSError), self.assertRaises(OSError):
            installer._manage(["upgrade", *self.new, "--approve", token], self.prefix)
        self.assertEqual(self.cli("example")["loaded"], "0.5.1.dev1")
        self.change("upgrade", *self.new)
        self.assertEqual(self.cli("example")["loaded"], "0.5.1.dev2")

    def test_active_reader_blocks_switch_but_not_status(self):
        token = self.cli("upgrade", "--plan", *self.new)["approval"]
        with store.locked(self.prefix, False):
            self.assertEqual(self.cli("upgrade", *self.new, "--approve", token, code=2)["reason"],
                             "installation_busy")
            self.cli("upgrade", "--check")
        with store.locked(self.prefix, True):
            self.assertEqual(self.cli("example", code=2)["reason"], "installation_busy")

    def test_tampered_new_release_can_be_recovered_without_import(self):
        self.change("upgrade", *self.new)
        key = store.load(self.prefix)["active"]
        path = self.prefix / "releases" / key / "thinkrelay"
        (path / "cli.py").write_bytes(b"raise SystemExit(40)")
        self.cli("example", code=2)
        self.cli("upgrade", "--check", code=2)
        self.change("rollback")
        self.assertEqual(self.cli("example")["loaded"], "0.5.1.dev1")

    def test_tampered_previous_release_is_not_reactivated(self):
        self.change("upgrade", *self.new)
        token = self.cli("rollback", "--plan")["approval"]
        key = store.load(self.prefix)["previous"]
        folder = self.prefix / "releases" / key / "thinkrelay"
        (folder / "module.py").symlink_to(folder / "cli.py")
        self.cli("rollback", "--approve", token, code=2)
        self.assertEqual(self.cli("example")["loaded"], "0.5.1.dev2")

    def test_unsafe_prefix_and_damaged_state(self):
        path = self.base / "project"
        (path / ".git").mkdir(parents=True)
        (path / ".git/HEAD").write_bytes(b"ref")
        self.launch(*self.initial, *self.new, "--prefix", path / "tool", code=2)
        (path / "link").symlink_to(self.home)
        self.launch(*self.initial, *self.new, "--prefix", path / "link/tool", code=2)
        self.assertFalse((self.home / "tool").exists())
        state = self.prefix / "state.json"
        state.write_bytes(state.read_bytes().replace(b'"generation":1', b'"generation":2'))
        self.assertEqual(self.cli("example", code=2)["reason"], "invalid_installation")
