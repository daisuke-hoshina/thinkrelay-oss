"""Linux process boundary for a single, non-interactive official CLI session."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import time

from . import claude_failure, runtime_sources
from .home_layout import inspect_layout
from .runtime_sources import CLI as _CLI
from .validation import Hold

_HOME = "/home/lab"
_ACCOUNT_LIMIT = 4 * 1024 * 1024


def _require(condition):
    if not condition:
        raise Hold("unverified_runtime", "adapter")


def _private_file(path):
    info = path.lstat()
    _require(path.resolve(strict=True) == path and stat.S_ISREG(info.st_mode)
             and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600
             and info.st_nlink == 1)
    return info


def _claude_account(path):
    """Read only the account metadata. Missing evidence never authorizes a launch."""
    from .cli import _decode

    ref = "adapter.claude-code"
    try:
        before = _private_file(path)
    except FileNotFoundError:
        raise Hold("claude_metadata_missing", ref) from None
    _require(before.st_size <= _ACCOUNT_LIMIT)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
    with os.fdopen(os.open(path, flags), "rb") as stream:
        _require(os.path.samestat(before, os.fstat(stream.fileno())))
        data = stream.read(_ACCOUNT_LIMIT + 1)
    after = _private_file(path)
    _require(os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns
             and len(data) == before.st_size)
    try:
        settings = _decode(data, ref)
    except Hold:
        raise Hold("claude_metadata_invalid", ref) from None
    if not isinstance(settings, dict) or not isinstance(settings.get("oauthAccount"), dict):
        raise Hold("claude_account_unverified", ref)
    account = settings["oauthAccount"]
    enabled = account.get("hasExtraUsageEnabled")
    if enabled is True:
        raise Hold("claude_extra_usage_enabled", ref)
    if enabled is not False:
        raise Hold("claude_extra_usage_unverified", ref)
    org = account.get("organizationUuid")
    if not isinstance(org, str) or not re.fullmatch(
            r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", org):
        raise Hold("claude_organization_unverified", ref)
    # A fresh subscription login may omit the reason for disabled overage.
    # The explicit boolean above is mandatory, even if a cached reason is present.
    if ("cachedExtraUsageDisabledReason" in settings
            and settings["cachedExtraUsageDisabledReason"] != "org_level_disabled"):
        raise Hold("claude_extra_usage_reason_unverified", ref)
    return hashlib.sha256(org.encode()).hexdigest(), before


def _runtime(adapter):
    sources = runtime_sources.select()
    runtime_sources.require_supported(sources, adapter)
    binary, credential = sources.paths(adapter)
    layout = inspect_layout(sources.login, [adapter], cli_home=sources.cli,
                            existing=sources.mode == "existing")
    issues = {(e["component"], e["reason"]) for e in layout["findings"]}
    if ("launcher", "wrong_target") in issues:
        raise Hold("unsupported_cli_target", "adapter." + adapter)
    if any((name, "missing") in issues for name in ("binary", "binary_parent", "launcher",
                                                     "launcher_parent")):
        raise Hold("cli_unavailable", "adapter." + adapter)
    if issues & {("login", "missing"), ("login_parent", "missing")}:
        raise Hold("login_missing", "adapter." + adapter)
    if ("login", "empty") in issues:
        raise Hold("login_empty", "adapter." + adapter)
    if ("metadata", "missing") in issues:
        raise Hold("claude_metadata_missing", "adapter.claude-code")
    _require(not issues)
    try:
        _require(binary.resolve(strict=True) == binary)
        info = binary.lstat()
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                 and info.st_size and info.st_nlink == 1
                 and info.st_mode & 0o100 and not info.st_mode & 0o6022)
        auth = _private_file(credential)
        _require(auth.st_size)
        files = [info, auth]
        organization = None
        if adapter == "claude-code":
            organization, metadata = _claude_account(sources.login / ".claude.json")
            files.append(metadata)
        identity = [runtime_sources.file_generation(s) for s in files]
        fingerprint = hashlib.sha256(repr((sources, adapter, identity, organization)).encode()).hexdigest()
        return binary, credential, fingerprint, organization
    except (OSError, KeyError, ValueError, TypeError, RecursionError, RuntimeError):
        raise Hold("unverified_runtime", "adapter") from None


def fingerprint(adapter):
    return _runtime(adapter)[2]


def _command(adapter, expected):
    binary, credential, actual, _ = _runtime(adapter)
    _require(actual == expected)
    args = _sandbox(adapter, binary, credential, network=True)
    # Bind only packaged modules. Never expose the parent checkout or a user site directory.
    package = Path(__file__).resolve().parent
    for module in package.glob("*.py"):
        _require(not module.is_symlink() and module.is_file())
        args.extend(["--ro-bind", str(module), "/opt/lib/thinkrelay/" + module.name])
    return args + _job() + [
        "import sys;sys.path.insert(0,'/opt/lib');"
        "from thinkrelay.isolation import _child;_child()"]


def _sandbox(adapter, binary, credential, *, network):
    """Same home, environment and file allowlist for the offline probe and real exchanges."""
    name, login, variable, _ = _CLI[adapter]
    account = _HOME + "/" + login
    directory = account.rsplit("/", 1)[0]
    environment = {"HOME": _HOME, "USER": "lab", "PATH": "/opt:/usr/bin:/bin",
                   "LANG": "C.UTF-8", "TERM": "dumb", "SHELL": "/bin/bash", variable: directory}
    if adapter == "claude-code":
        for key in ("DISABLE_AUTOUPDATER", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
                    "CLAUDE_CODE_DISABLE_AUTO_MEMORY", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS",
                    "CLAUDE_CODE_IDE_SKIP_AUTO_INSTALL"):
            environment[key] = "1"
    args = ["/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--new-session",
            "--die-with-parent", "--disable-userns", "--cap-drop", "ALL", "--clearenv"]
    if network:
        args.append("--share-net")
    for key, value in environment.items():
        args.extend(["--setenv", key, value])
    args.extend(["--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                 "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                 "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run",
                 "--tmpfs", "/home", "--dir", _HOME, "--perms", "0700", "--dir", directory,
                 "--ro-bind", str(binary), "/opt/" + name, "--ro-bind", str(credential), account])
    for item in ("hosts", "nsswitch.conf", "resolv.conf", "ssl/certs/ca-certificates.crt",
                 "passwd", "group"):
        args.extend(["--ro-bind", "/etc/" + item, "/etc/" + item])
    return args


def _job():
    return ["--tmpfs", "/job", "--remount-ro", "/job", "--chdir", "/job",
            "--", "/usr/bin/python3", "-IBS", "-c"]


def _child():
    import sys
    from . import claude_adapter, codex_adapter

    def receive():
        print("ready", flush=True)
        return json.loads(sys.stdin.readline())

    try:
        request = json.loads(sys.stdin.readline())
        module = {"claude-code": claude_adapter, "codex": codex_adapter}[request.pop("adapter")]
        result = module.exchange(**request, receive=receive)
        print(json.dumps(result), flush=True)
    except Hold as error:
        code = error.args[0]
        if isinstance(error, claude_failure.ClaudeFailure):
            print(json.dumps(error.record()), flush=True)
        elif isinstance(code, str) and re.fullmatch("[a-z_]{1,64}", code):
            print(json.dumps({"hold": code}), flush=True)
        sys.exit(2)


def _failure(data, default, tool):
    try:
        record = json.loads(data)
        reason = record["hold"]
        if set(record) != {"hold"}:
            failure = claude_failure.decode(record, child=True)
            if tool != "claude-code" or data != (json.dumps(failure.record()) + "\n").encode():
                raise Hold("invalid_diagnostic", "adapter")
            raise failure
        if tool == "claude-code" and (reason != "claude_invalid_request"
                                      or data != (json.dumps(record) + "\n").encode()):
            raise Hold("invalid_diagnostic", "adapter")
        if isinstance(reason, str) and re.fullmatch("[a-z_]{1,64}", reason):
            raise Hold(reason, "adapter")
    except (ValueError, TypeError, KeyError, RecursionError):
        pass
    raise Hold(default, "adapter")


@contextmanager
def _login_lease(plan, check):
    """Serialize cooperating ThinkRelay clients only. Never create a lock in a login home."""
    adapter = plan["adapter"]
    sources = runtime_sources.select()
    runtime_sources.require_supported(sources, adapter)
    directory = sources.paths(adapter)[1].parent
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        deadline = time.monotonic() + 185
        waiting = getattr(check, "login_wait", None)
        while True:
            check()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if waiting is not None:
                    waiting()
                    waiting = None
                if time.monotonic() >= deadline:
                    raise Hold("login_busy", "adapter." + adapter) from None
                time.sleep(0.1)
        _require(os.path.samestat(directory.lstat(), os.fstat(fd))
                 and sources == runtime_sources.select() and fingerprint(adapter) == plan["runtime"])
        check()
        yield
    finally:
        os.close(fd)


def exchange(plan, prompt, check, authorize):
    """No payload enters the child before preflight and a second authorization check."""
    with _login_lease(plan, check):
        sources = runtime_sources.select()
        tool = plan["adapter"]
        credential = sources.paths(tool)[1]
        expected = runtime_sources.file_generation(_private_file(credential))
        check(starting=True)

        def monitor():
            check()
            try:
                current = runtime_sources.file_generation(credential.lstat())
            except OSError:
                current = None
            if current != expected or sources != runtime_sources.select():
                raise Hold("login_changed", "adapter." + tool)

        monitor()
        reply = _exchange(plan, prompt, monitor, authorize)
        # A replacement after intent leaves an unconfirmed run. Never launch it again.
        monitor()
        return reply


def _exchange(plan, prompt, check, authorize):
    command = _command(plan["adapter"], plan["runtime"])
    request = {key: plan[key] for key in ("adapter", "model", "effort", "run_id")}
    if plan["adapter"] == "claude-code":
        _, _, current, request["organization"] = _runtime(plan["adapter"])
        _require(current == plan["runtime"])
    deadline = time.monotonic() + 180
    with subprocess.Popen(command, cwd="/", env={"PATH": "/usr/bin:/bin"},
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            def handoff():
                # Only the bounded local pipe write is inside the Hub's send guard.
                data = memoryview((json.dumps(prompt) + "\n").encode())
                limit = min(deadline, time.monotonic() + 5)
                fd = process.stdin.fileno()
                os.set_blocking(fd, False)
                with selectors.DefaultSelector() as poll:
                    poll.register(fd, selectors.EVENT_WRITE)
                    while data:
                        check()
                        if time.monotonic() >= limit:
                            raise Hold("adapter_timeout", "adapter")
                        if poll.select(0.25):
                            data = data[os.write(fd, data):]

            process.stdin.write((json.dumps(request) + "\n").encode())
            process.stdin.flush()
            with selectors.DefaultSelector() as poll:
                poll.register(process.stdout, selectors.EVENT_READ)
                ready = bytearray()
                while len(ready) < 256 and not ready.endswith(b"\n"):
                    check()
                    if time.monotonic() >= deadline:
                        raise Hold("preflight_timeout", "adapter")
                    if poll.select(0.25):
                        part = os.read(process.stdout.fileno(), 256)
                        if not part:
                            break
                        ready.extend(part)
            if ready != b"ready\n":
                _failure(ready, "preflight_failed", plan["adapter"])
            authorize(handoff)
            while True:
                check()
                if time.monotonic() >= deadline:
                    raise Hold("adapter_timeout", "adapter")
                try:
                    data, _ = process.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if process.returncode or len(data) > 1024 * 1024:
                _failure(data if len(data) <= 256 else b"", "adapter_failed", plan["adapter"])
            return json.loads(data)
        finally:
            if process.poll() is None:
                process.kill()
