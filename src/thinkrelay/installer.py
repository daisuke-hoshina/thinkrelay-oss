"""Offline installer and stable launcher. No dependency on the selected release."""

import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

from . import release_store as store
from .release_route import connection_route
from .release_store import Blocked, digest, encode, require

# This capability belongs to the fixed launcher, never to a selected wheel.
CONNECTION_ROUTING = 1
_CONNECTION_RECOVERY = {"mailbox": ("status", "stop", "ack"),
                        "connect": ("status", "revoke"),
                        "session": ("check", "status", "updates", "read-update", "ack-update",
                                    "stage-status", "stage-stop", "stage-collect",
                                    "receive-stop", "confirm-worker", "confirm-stop")}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Blocked("invalid_arguments")


class Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        require(getattr(namespace, self.dest) is None, "duplicate_argument")
        setattr(namespace, self.dest, values)


def _sources():
    # The trusted installer is a small, stable zipapp. No imports from candidate wheels.
    for name in ("wheel_package.py", "release_store.py", "release_route.py", "installer.py"):
        yield "_manager/" + name, __loader__.get_data(str(Path(__file__).with_name(name)))


def _archive(*, embedded=None):
    out = io.BytesIO()
    if embedded is None:
        python = os.fsencode(sys.executable)
        require(python.startswith(b"/") and not re.search(rb"\s", python)
                and len(python) < 235, "unsupported_interpreter_path")
        out.write(b"#!" + python + b" -IBS\n")
    with zipfile.ZipFile(out, "w") as archive:
        def add(name, data):
            archive.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)

        add("_manager/__init__.py", b"")
        for name, data in _sources():
            add(name, data)
        if embedded is not None:
            add("package.whl", embedded)
            add("sha256", digest(embedded))
        entry = "bootstrap" if embedded is not None else "launch"
        add("__main__.py", f"from _manager.installer import {entry}\nraise SystemExit({entry}())\n")
    return out.getvalue()


def _wheel(args):
    require(args.wheel and args.sha256 and re.fullmatch(store.HEX, args.sha256),
            "wheel_and_digest_required")
    path = Path(os.path.abspath(args.wheel))
    require(path.suffix == ".whl" and path.resolve(strict=True) == path, "unsafe_wheel")
    return store.read(path, private=False), args.sha256


def _installation(argv, embedded):
    parser = Parser(prog="thinkrelay install", allow_abbrev=False)
    parser.add_argument("--prefix", action=Once)
    parser.add_argument("--plan", action="count", default=0)
    if not embedded:
        parser.add_argument("--wheel", action=Once, required=True)
        parser.add_argument("--sha256", action=Once, required=True)
        parser.add_argument("--bundle", action=Once, help="単体インストーラーの出力先")
    args = parser.parse_args(argv)
    require(args.plan <= 1, "duplicate_argument")
    if embedded:
        with zipfile.ZipFile(sys.argv[0]) as archive:
            data = archive.read("package.whl")
            expected = archive.read("sha256").decode("ascii")
    else:
        data, expected = _wheel(args)
    info, files = store.unpack(data, expected)
    if not embedded and args.bundle is not None:
        require(not args.plan and args.prefix is None, "invalid_arguments")
        packed = _archive(embedded=data)
        store.create(Path(args.bundle), packed)
        return dict(status="bundled", release=info, installer_sha256=digest(packed))

    root = Path(args.prefix) if args.prefix is not None else Path.home() / ".thinkrelay-cli"
    store.new_root(root)
    app = _archive()
    if args.plan:
        return dict(status="plan", release=info, executable=str(root / "bin/thinkrelay"))
    folder = Path(tempfile.mkdtemp(dir=root.parent, prefix=".thinkrelay-install-"))
    (folder / "bin").mkdir(mode=0o700)
    (folder / "releases").mkdir(mode=0o700)
    store.create(folder / "bin/thinkrelay", app, 0o700)
    store.sync(folder / "bin")
    state = dict(schema=1, generation=1, installation=os.urandom(32).hex(),
                 previous=None, releases={}, projects={})
    state["active"] = store.stage(folder, state, data, info, files)
    store.save(folder, state)
    store.publish(folder, root)
    return dict(status="installed", release=info, executable=str(root / "bin/thinkrelay"))


def _change(args, root, state, rollback):
    active, previous = state["active"], state["previous"]
    current = state["releases"][active]
    report = dict(current=current, previous=state["releases"].get(previous),
                  generation=state["generation"], bound_projects=len(state["projects"]))
    if rollback:
        require(previous is not None, "rollback_unavailable")
        target = state["releases"][previous]
        store.verify(root, state, previous)
    else:
        store.verify(root, state, active)
        if args.check and args.wheel is None and args.sha256 is None:
            return dict(report, status="verified")
        data, expected = _wheel(args)
        target, files = store.unpack(data, expected)
        if target == current and args.check:
            return dict(report, status="current")
        require(store.version_key(target["version"]) > store.version_key(current["version"]),
                "newer_release_required")
        require(all(old["version"] != target["version"] or old == target
                    for old in state["releases"].values()), "version_digest_conflict")
    report.update(target=target, operation="rollback" if rollback else "upgrade",
                  scope="new_projects", migrate_state=False)
    if args.check:
        return dict(report, status="compatible")
    # Bind to the entire registry, including projects added after the plan.
    token = digest(encode([report, state, digest(os.fsencode(root))]))
    if args.plan:
        return dict(report, status="plan", approval=token)
    require(args.approve == token, "approval_mismatch")
    if rollback:
        store.smoke(store.verify(root, state, previous))
        store.verify(root, state, previous)
        state.update(active=previous, previous=None)
    else:
        key = store.stage(root, state, data, target, files)
        state.update(active=key, previous=active)
    state["generation"] += 1
    store.save(root, state)
    return dict(status="rolled_back" if rollback else "upgraded", current=target,
                generation=state["generation"], scope="new_projects")


def _manage(argv, root):
    rollback = argv[0] == "rollback"
    parser = Parser(prog="thinkrelay " + argv[0], allow_abbrev=False)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="count", default=0)
    action.add_argument("--plan", action="count", default=0)
    action.add_argument("--approve", action=Once, metavar="HASH")
    if not rollback:
        parser.add_argument("--wheel", action=Once)
        parser.add_argument("--sha256", action=Once)
    args = parser.parse_args(argv[1:])
    require(args.check <= 1 and args.plan <= 1, "duplicate_argument")
    with store.locked(root, args.approve is not None):
        return _change(args, root, store.load(root), rollback)


def _binding(area):
    store.directory(area)
    return digest(store.read(area / "binding.json"))


def _register(main, root, state, location, area):
    # Another installation may have created the area after our initial absence check.
    # A successful idempotent setup ("ready") is not evidence that we created it.
    with redirect_stdout(io.StringIO()) as output:
        result = main()
    if result:
        print(output.getvalue(), end="")
        return result
    report = json.loads(output.getvalue())
    require(report["status"] == "created" and ".thinkrelay" in report["changes"]
            and report["launch_authorized"] is False, "project_registration_conflict")
    state["projects"][location] = dict(binding=_binding(area), release=state["active"])
    try:
        store.save(root, state)
    except (OSError, Blocked):
        raise Blocked("registration_incomplete") from None
    return report


def _connection_release(argv, state, binding, area):
    if binding is None:
        require(not os.path.lexists(area), "unmanaged_project")
        category = "unbound"
    elif _binding(area) != binding["binding"]:
        category = "changed"
    else:
        category = "current" if binding["release"] == state["active"] else "retired"
    recovery = len(argv) > 1 and argv[1] in _CONNECTION_RECOVERY[argv[0]]
    decision = connection_route(launcher="scoped", binding=category, recovery=recovery)
    require(decision == "use_pinned", decision)
    return binding["release"]


def _dispatch(argv, root):
    # The shared lock is held through the entire invocation, including a Hub run.
    command = argv[0] if argv else ""
    setup = command == "setup"
    scoped = command in ("setup", "hub", "adapter", "hooks", "continuity", "watch") or (
        command == "doctor" and ("--project" in argv or sys.stdin and sys.stdin.isatty()))
    with store.locked(root, setup):
        state = store.load(root)
        cwd = Path.cwd()
        area = cwd / ".thinkrelay"
        location = digest(os.fsencode(cwd))
        binding = state["projects"].get(location)
        key = state["active"]
        if command == "--version":
            require(len(argv) == 1, "invalid_arguments")
            return dict(status="managed", connection_routing="scoped", current=state["releases"][key],
                        project=state["releases"][binding["release"]] if binding else None)
        if command in _CONNECTION_RECOVERY:
            key = _connection_release(argv, state, binding, area)
        elif scoped:
            if binding is not None:
                require(_binding(area) == binding["binding"], "project_binding_changed")
                key = binding["release"]
                if key != state["active"]:
                    # Allow reconciliation and recovery, never accept new work on a retired release.
                    permitted = {"hub": ("resume", "status", "stop"),
                                 "adapter": ("status", "stop", "result"),
                                 "hooks": ("handle", "status", "disable")}
                    require(command in ("doctor", "continuity", "watch") or
                            len(argv) > 1 and argv[1] in permitted.get(command, ()),
                            "retired_project")
            else:
                require(not os.path.lexists(area), "unmanaged_project")
                require(setup, "setup_required")
        path = store.verify(root, state, key)
        sys.path.insert(0, str(path))
        from thinkrelay.cli import main
        if setup and binding is None and not {"--plan", "--help", "-h"}.intersection(argv):
            return _register(main, root, state, location, area)
        if command != "watch":
            return main()
    # The verified release directory stays pinned. An idle screen must not
    # hold the management lock against setup, upgrades or rollback.
    return main()


def _run(func, *args):
    try:
        require(sys.platform == "linux" and sys.version_info >= (3, 12), "unsupported_platform")
        result = func(*args)
        if isinstance(result, int):
            return result
        print(json.dumps(result))
        return 0
    except Blocked as exc:
        reason = exc.args[0]
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError,
            zipfile.BadZipFile, subprocess.SubprocessError):
        reason = "installation_unverified"
    print(json.dumps(dict(decision="hold", reason=reason)))
    return 2


def install(argv):
    return _run(_installation, argv, False)


def bootstrap():
    return _run(_installation, sys.argv[1:], True)


def launch():
    argv = sys.argv[1:]
    root = Path(os.path.abspath(sys.argv[0])).parent.parent
    func = _manage if argv[:1] in (["upgrade"], ["rollback"]) else _dispatch
    return _run(func, argv, root)
