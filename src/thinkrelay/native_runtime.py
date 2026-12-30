"""Offline startup of a pinned Native client. No credentials, prompt, or turn entry point."""

import hashlib
import os
from pathlib import Path
import secrets
import stat
import subprocess
import tempfile
import time
import uuid

from .adapter import digest, encode, login_recovery
from .native import startup_inputs
from .project import inspect_project
from .runtime_sources import CLI, select
from .validation import Hold, identifier


_PINS = {
    "claude-code": ("2.1.358", "b4867406bbf4053e627d466a46dde08b509962e4f0cd240deefc08ed440617d5"),
    "codex": ("0.180.0", "046cfe6da4cb02263537141873d63f8a7b457062aabc4a47d99a08c37ccec51b"),
}
# Reference from the empty Linux lab, never learned from a user's startup.
_CONFIG = "456fe29c38768f905f425484690614c7b84063aaa85a3227208c1d451b2829cb"
_LAYERS = "14ccdabdd5f09063aead259555ba340213a167df7f97292ecbb6769f4c4c532b"
_SKILLS = "e94eba5f2305ee0dce3e6532514be323f8c52d246ce1659bb7383476444cb900"
_HOME = Path("/home/lab")
_JOB = Path("/job")


def _require(ok, reason):
    if not ok:
        raise Hold(reason, "native")


def _skills(folder):
    files = {}
    for path in folder.rglob("*"):
        info = path.lstat()
        _require(len(files) < 128 and (stat.S_ISDIR(info.st_mode) or
                 (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 4194304)),
                 "native_extensions_unverified")
        files[str(path.relative_to(folder))] = None if path.is_dir() else digest(path.read_bytes())
    return digest(encode(files))


def _before_thread(state, hooks, *, fixture=False, listener=False):
    _require(digest(encode(state.get("config"))) == _CONFIG
             and digest(encode(state.get("layers"))) == _LAYERS, "native_config_changed")
    expected = dict(data=[dict(cwd=str(_JOB), hooks=[], warnings=[], errors=[])])
    _require(hooks == expected, "native_hooks_unverified")
    # "extensions" is an aggregate label. An extra plugin beside skills must not
    # disappear into that same label.
    dirs = set()
    for path in (_HOME / ".codex").iterdir():
        _require(not path.is_symlink(), "native_extensions_unverified")
        if path.is_dir():
            dirs.add(path.name)
        else:
            _require((fixture and path.name == "auth.json") or path.name == "installation_id" or path.name.endswith(
                     (".sqlite", ".sqlite-shm", ".sqlite-wal")), "native_extensions_unverified")
    if listener:
        control = _HOME / ".codex/app-server-control"
        lock = control / "app-server-startup.lock"
        _require("app-server-control" in dirs and list(control.iterdir()) == [lock]
                 and lock.lstat().st_mode == stat.S_IFREG | 0o600
                 and lock.lstat().st_nlink == 1 and not lock.stat().st_size,
                 "native_extensions_unverified")
        dirs.remove("app-server-control")
    _require(dirs <= {"skills", "tmp", ".tmp"}
             and startup_inputs(_JOB, _HOME, ["codex"]) == {("home", "codex", "extensions")}
             and _skills(_HOME / ".codex/skills") == _SKILLS, "native_extensions_unverified")


def _peer(process, tool):
    """Only the direct child on our private control pipes. Never inspect a supplied PID."""
    root = Path("/proc", str(process.pid))
    _require(process.poll() is None and root.stat().st_uid == os.geteuid()
             and (root / "exe").samefile(Path("/opt", CLI[tool][0]))
             and (root / "cwd").samefile(_JOB) and process.poll() is None, "native_unverified_peer")


def _delivery(tool, process, session, project_id, verify_session):
    """Exercise our local receiver while the verified client lives. No CLI messages."""
    from . import connect

    role = "hub" if tool == "claude-code" else "implementation"
    address = dict(project_id=project_id, role=role)
    proof = dict(session_id=session, key=secrets.token_hex(32))
    selection = dict(address, **proof, expires_at=int(time.time()) + 60)

    def exchange(action, args):
        # Revocation must be possible even if the receiving application has exited.
        if action != "revoke":
            _peer(process, tool)
            verify_session()
        result = connect.execute(_JOB, action, args)
        _require(result["launch_authorized"] is False and result["external_identity_verified"] is False,
                 "native_unverified_peer")
        return result

    # The project ID comes only from setup of the empty tmpfs checkout in _child.
    preview = exchange("plan", selection)
    _require(preview["adapter"] == tool and preview["session_fingerprint"] == digest(session.encode()),
             "native_unverified_peer")
    registered = exchange("register", dict(selection, approval=preview["approval"]))
    target = dict(address, registration_id=registered["registration_id"])
    receiver = dict(target, **proof)
    message = dict(target, notice_id="fixture-1")
    first = exchange("notify", message)
    waited = exchange("wait", dict(receiver, seconds=1))
    resumed = exchange("resume", receiver)
    _require(not first["duplicate"] and waited["pending"] == resumed["pending"] == ["fixture-1"],
             "native_delivery_unverified")
    ack = exchange("ack", dict(message, **proof))
    _require(not ack["duplicate"] and exchange("resume", receiver)["pending"] == []
             and exchange("revoke", target)["status"] == "revoked", "native_delivery_unverified")
    try:
        exchange("resume", receiver)
    except Hold as exc:
        _require(exc.args[0] == "stale_registration", "native_delivery_unverified")
    else:
        raise Hold("native_delivery_unverified", "native")
    _peer(process, tool)


def _initialize(server):
    server.call("initialize", clientInfo=dict(name="thinkrelay", version="1.0.0b1"),
                capabilities=dict(experimentalApi=True))
    server.send(method="initialized")


def _read_thread(server, key):
    _require(identifier(key) and server.thread in (None, key), "native_unverified_peer")
    server.thread = key
    current = server.call("thread/read", threadId=key, includeTurns=False)["thread"]
    _require(current["id"] == key and current["cwd"] == str(_JOB)
             and current["ephemeral"] is True and current.get("turns") == [], "native_unverified_peer")


def _selected_thread(server, key):
    loaded = server.call("thread/loaded/list")
    _require(loaded.get("data") == [key] and loaded.get("nextCursor") is None, "native_unverified_peer")
    _read_thread(server, key)


def _codex(*, fixture=False, observe=False, project_id=None, existing=False, on_ready=None,
           receiver=_delivery):
    from .codex_adapter import _client
    if existing:
        from .native_peer import listener, connection
    # _client sets CODEX_HOME explicitly. The pinned CLI expects it to exist.
    (_HOME / ".codex").mkdir(mode=0o700, exist_ok=fixture)
    with (listener() if existing else _client()) as server:
        _initialize(server)
        state = server.call("config/read", cwd=str(_JOB), includeLayers=True)
        hooks = server.call("hooks/list", cwds=[str(_JOB)])
        _before_thread(state, hooks, fixture=fixture, listener=existing)
        start = server.call("thread/start", cwd=str(_JOB), ephemeral=True, modelProvider="openai",
                            approvalPolicy="never", sandbox="read-only")
        thread = start["thread"]
        _require(start["approvalPolicy"] == "never" and start["sandbox"]["type"] == "readOnly"
                 and not start["sandbox"].get("networkAccess") and start["modelProvider"] == "openai"
                 and not start["instructionSources"] and thread["ephemeral"] is True
                 and thread["turns"] == [], "native_unsafe_thread")
        if observe:
            _peer(server.process, "codex")
            key = thread["id"]
            _require(thread["cwd"] == str(_JOB), "native_unverified_peer")
            _read_thread(server, key)
            if existing:
                with connection(server.process) as second:
                    _initialize(second)
                    _selected_thread(second, key)
                    if project_id:
                        receiver("codex", server.process, key, project_id,
                                 lambda: _selected_thread(second, key))
            _peer(server.process, "codex")
        if on_ready:
            on_ready("codex", server.process)


def _claude(*, observe=False, project_id=None, existing=False, on_ready=None, receiver=_delivery):
    from .claude_adapter import _client, _ENV, _events, _send
    args = ["--restricted", "--strict-mcp-config", "--disallowedTools", "mcp__*", "--tools", "",
            "--no-chrome", "--permission-mode", "dontAsk", "--no-session-persistence", "--print",
            "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--max-turns", "1"]
    session = str(uuid.uuid4())
    if observe:
        args.extend(["--session-id", session])
    seen = False
    with _client(args, _ENV.copy()) as proc:
        _send(proc, dict(type="control_request", request_id="probe", request=dict(subtype="initialize")))
        for event in _events(proc, bytearray()):
            if event.get("type") == "system" and event.get("subtype") == "ui_invalidate":
                if observe:
                    _require(event.get("session_id") == session, "native_unverified_peer")
                    seen = True
                continue
            reply = event.get("response", {})
            _require(event.get("type") == "control_response" and reply.get("request_id") == "probe"
                     and reply.get("subtype") == "success", "native_initialization_failed")
            if observe:
                metadata = reply["response"]
                _require(seen and type(metadata["pid"]) is int and metadata["pid"] == proc.pid
                         and metadata["claude_code_version"] == _PINS["claude-code"][0],
                         "native_unverified_peer")
                _peer(proc, "claude-code")
                if existing:
                    from .native_peer import session_record
                    session_record(proc, session)
                    if project_id:
                        receiver("claude-code", proc, session, project_id,
                                 lambda: session_record(proc, session))
            if on_ready:
                on_ready("claude-code", proc)
            return
        raise Hold("native_initialization_failed", "native")


def _fixture_login(tool):
    path = _HOME / CLI[tool][1]
    _require(path.is_file() and not path.is_symlink() and path.read_bytes() == b"{}"
             and os.statvfs(path).f_flag & os.ST_RDONLY, "native_fixture_unverified")
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_ctime_ns


def _child(tool, mode="empty"):
    os.umask(0o077)
    fixture = mode in ("separation", "rotation")
    expected = {_HOME / CLI[tool][1].split("/")[0]} if fixture else set()
    devices = Path("/proc/net/dev").read_text().splitlines()[2:]
    mounts = {row.split()[1]: row.split()[2] for row in Path("/proc/mounts").read_text().splitlines()}
    delivery = mode in ("delivery", "owner")
    job_isolated = (mounts.get("/") == "tmpfs" and "/job" not in mounts
                    if delivery else mounts.get("/job") == "tmpfs")
    _require(Path.home() == _HOME and Path.cwd() == _JOB and set(_HOME.iterdir()) == expected
             and not list(_JOB.iterdir()) and not list(Path("/etc").iterdir())
             and job_isolated and all(mounts.get(p) == "tmpfs" for p in ("/home", "/tmp", "/etc", "/run"))
             and [row.split(":")[0].strip() for row in devices] == ["lo"], "native_boundary_unverified")
    with Path("/opt", CLI[tool][0]).open("rb") as stream:
        _require(hashlib.file_digest(stream, "sha256").hexdigest() == _PINS[tool][1], "native_wrong_cli")
    with open("/etc/passwd", "x") as users, open("/etc/group", "x") as groups:
        users.write(f"lab:x:{os.getuid()}:{os.getgid()}::/home/lab:/bin/bash\n")
        groups.write(f"lab:x:{os.getgid()}:\n")
    if fixture:
        path = _HOME / CLI[tool][1]
        _require(list(path.parent.iterdir()) == [path], "native_fixture_unverified")
        before = _fixture_login(tool)
    project_id = None
    if delivery:
        from . import project
        project._git(_JOB, "init", "--template=", "-q")
        project_id = "fixture-" + uuid.uuid4().hex
        _require(project.setup(_JOB, project_id=project_id)["status"] == "created",
                 "native_boundary_unverified")
    _require(not startup_inputs(_JOB, _HOME, [tool]), "native_startup_inputs")
    on_ready = None
    if mode == "rotation":
        from .native_rotation import _observe
        on_ready = _observe
    receiver = _delivery
    if mode == "owner":
        from .native_owner_probe import exercise
        receiver = exercise
    options = dict(observe=mode in ("peer", "existing") or delivery, project_id=project_id,
                   existing=mode == "existing" or delivery, on_ready=on_ready, receiver=receiver)
    if tool == "codex":
        _codex(fixture=fixture, **options)
    else:
        _claude(**options)
    if mode == "separation":
        _require(before == _fixture_login(tool), "native_fixture_changed")
    print("initialized")


def _command(tool, fd, *, mode="empty", fixture_fd=None):
    command = ["/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
               "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv",
               "--hostname", "lab", "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
               "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
               "--dev", "/dev", "--proc", "/proc"]
    for folder in ("/tmp", "/home", "/run", "/etc"):
        command.extend(["--tmpfs", folder])
    # Git project roots cannot be mount points. Use a directory on bwrap's private tmpfs.
    command.extend(["--dir" if mode in ("delivery", "owner") else "--tmpfs", "/job"])
    for module in Path(__file__).resolve().parent.glob("*.py"):
        _require(module.is_file() and not module.is_symlink(), "native_boundary_unverified")
        command.extend(["--ro-bind", str(module), "/libexec/thinkrelay/" + module.name])
    command.extend(["--dir", str(_HOME)])
    if mode in ("separation", "rotation"):
        _require(fixture_fd is not None, "native_fixture_unverified")
        command.extend(["--ro-bind", f"/proc/self/fd/{fixture_fd}", str(_HOME / CLI[tool][1])])
    elif mode == "owner":
        _require(fixture_fd is not None, "native_fixture_unverified")
        command.extend(["--ro-bind", f"/proc/self/fd/{fixture_fd}", "/run/owner"])
    return command + [
        "--chdir", str(_JOB), "--ro-bind", f"/proc/self/fd/{fd}",
        "/opt/" + CLI[tool][0], "--setenv", "HOME", str(_HOME), "--setenv", "LANG", "C.UTF-8",
        "--setenv", "PATH", "/opt:/usr/bin:/bin", "--", "/usr/bin/python3", "-IBS", "-c",
        "import sys;sys.path.insert(0,'/libexec');from thinkrelay.native_runtime import _child;"
        "_child(sys.argv[1],sys.argv[2])", tool, mode]


def _run(tool, fd, mode, fixture_fd=None):
    result = subprocess.run(_command(tool, fd, mode=mode, fixture_fd=fixture_fd),
                            pass_fds=(fd,) if fixture_fd is None else (fd, fixture_fd),
                            env={}, cwd="/", timeout=30, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    _require(result.returncode == 0 and result.stdout == b"initialized\n", "native_probe_unverified")


def _separation(tool, fd):
    # The source is always generated here. No login path or credential value is accepted.
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        base = Path(folder)
        login = base / CLI[tool][1]
        login.parent.mkdir(mode=0o700)
        (login.parent / "config.toml").write_text("invalid = [")
        (login.parent / "settings.json").write_text('{"hooks":{}}')
        (login.parent / "AGENTS.md").write_text("private fixture")
        (base / ".claude.json").write_text('{"mcpServers":{"fixture":{}}}')
        login.write_bytes(b"{}")
        login.chmod(0o600)

        def snapshot():
            return {p: (p.stat().st_ino, p.stat().st_ctime_ns, p.read_bytes())
                    for p in base.rglob("*") if p.is_file()}

        before = snapshot()
        with login.open("rb") as source:
            for _ in range(2):
                _run(tool, fd, "separation", source.fileno())
                _require(before == snapshot(), "native_fixture_changed")


def probe(root, tool, *, mode="empty"):
    _require(mode in ("empty", "separation", "peer", "delivery", "rotation", "existing", "owner"),
             "native_invalid_mode")
    config, stopped = inspect_project(root)
    _require(not stopped, "project_stopped")
    _require(tool in _PINS and tool in {r["adapter"] for r in config["roles"].values()}, "invalid_adapter")
    sources = select()
    sources.check_project(root)
    binary, _ = sources.paths(tool)
    try:
        _require(binary.resolve(strict=True) == binary, "native_wrong_cli")
        fd = os.open(binary, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                     and info.st_nlink == 1 and info.st_mode & 0o100 and not info.st_mode & 0o6022,
                     "native_wrong_cli")
            if mode == "separation":
                _separation(tool, fd)
            elif mode == "rotation":
                from . import native_rotation
                native_rotation.run(tool, fd)
            elif mode == "owner":
                from . import native_owner_probe
                native_owner_probe.run(tool, fd)
            else:
                _run(tool, fd, mode)
        finally:
            os.close(fd)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        raise Hold("native_probe_unavailable", "native") from None
    _require(inspect_project(root) == (config, False), "project_changed")
    report = dict(status="initialized", adapter=tool, version=_PINS[tool][0], scope="offline_empty_home",
                  network=False, authentication="not_checked", turns=0, launch_authorized=False)
    if mode == "separation":
        report.update(scope="offline_synthetic_login", starts=2, readonly=True, source_unchanged=True)
    if mode == "rotation":
        report.update(scope="offline_synthetic_rotation", concurrent_readers=2, readonly=True,
                      in_place="change_visible", replacement="old_inode_retained",
                      on_login_change=login_recovery("recheck_login_and_replan"),
                      login_refresh="not_checked", reuse_authorized=False)
    if mode in ("peer", "delivery", "existing", "owner"):
        report.update(scope="offline_child", process="verified", cwd="verified",
                      session="thread_read" if tool == "codex" else "session_event",
                      external_identity_verified=False)
    if mode in ("existing", "delivery", "owner"):
        report.update(application_delivery="not_checked",
                      independent_check="second_client" if tool == "codex" else "session_record")
    if mode == "existing":
        report.update(scope="offline_existing_fixture")
    if mode == "delivery":
        report.update(receiver="synthetic_local", acknowledged=1, pending=0, registration="revoked",
                      receiver_rechecked=True)
    if mode == "owner":
        report.update(scope="offline_owner", projects=2, acknowledged=4, foreign_rejected=2,
                      duplicates_rejected=2, during_update_held=2, rotation_held=2,
                      while_stopped_held=2, restart_held=2, fresh_acknowledged=2, pending_at_stop=4,
                      owner_generation="synthetic", reuse_authorized=False)
    return report
