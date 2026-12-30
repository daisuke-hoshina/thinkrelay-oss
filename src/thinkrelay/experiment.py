"""TP-only CPU job registration and execution of one already reserved stage operation.

No model-supplied path, executable, shell command or result dictionary is used.
Linux system libraries and the owner-managed local installation are trusted.
"""
from contextlib import contextmanager, ExitStack
import hashlib
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import tempfile
import time

from . import experiment_io, experiment_policy, project
from .validation import Hold, fields

PROFILE = "python-cpu-v1"
_RUNTIME = Path("/usr/bin/python3")


def _require(ok, reason="invalid_experiment"):
    if not ok:
        raise Hold(reason, "experiment")


def validate(task):
    """Only local TP code constructs descriptors. Hub control messages carry an ID."""
    fields(task, "experiment", "resource", "id", "spec")
    _require(task["resource"] == PROFILE)
    try:
        frozen = experiment_policy.freeze_job(task["spec"])
    except (ValueError, TypeError):
        raise Hold("invalid_experiment", "experiment") from None
    _require(type(task["id"]) is str and task["id"] == task["spec"]["job_id"])
    return frozen


@contextmanager
def _source(directory, name, maximum):
    entry = project._entry(directory, name)
    _require(entry and stat.S_ISREG(entry.st_mode) and entry.st_uid == os.geteuid()
             and stat.S_IMODE(entry.st_mode) == 0o600 and entry.st_nlink == 1
             and entry.st_size <= maximum, "unsafe_experiment_source")
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY
    with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
        _require(os.path.samestat(entry, os.fstat(stream.fileno())), "experiment_changed")
        yield stream
        end = project._entry(directory, name)
        _require(end and os.path.samestat(entry, end) and entry.st_ctime_ns == end.st_ctime_ns
                 and entry.st_size == end.st_size, "experiment_changed")


@contextmanager
def _sources(root, name):
    # Validate before opening any user-selected component. Do not follow aliases.
    _require(type(name) is str and re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", name))
    try:
        _, stopped = project.inspect_project(root)
        _require(not stopped, "project_stopped")
        with ExitStack() as stack:
            parent = stack.enter_context(project._directory(None, root))
            for part in (project.PRIVATE, "artifacts", "experiments", name):
                parent = stack.enter_context(project._directory(parent, part))
                info = os.fstat(parent)
                _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700,
                         "unsafe_experiment_registry")
            program = stack.enter_context(_source(parent, "program.py", 1 << 20))
            data = stack.enter_context(_source(parent, "input.bin", 1 << 40))
            runtime = stack.enter_context(_RUNTIME.open("rb"))
            yield runtime, program, data
    except OSError:
        raise Hold("experiment_source_unavailable", "experiment") from None


def _description(root, job_id, *, argv, wall_seconds, memory_mib, output_bytes, metrics):
    with _sources(root, job_id) as (runtime, program, data):
        return dict(job_id=job_id, argv=argv, wall_seconds=wall_seconds, memory_mib=memory_mib,
                    output_bytes=output_bytes, metrics=metrics, input_size=os.fstat(data.fileno()).st_size,
                    runtime_sha256=hashlib.file_digest(runtime, "sha256").hexdigest(),
                    program_sha256=hashlib.file_digest(program, "sha256").hexdigest(),
                    input_sha256=hashlib.file_digest(data, "sha256").hexdigest())


def describe(root, job_id, *, argv, wall_seconds, memory_mib, output_bytes, metrics):
    """Read-only preview, including digests, to add after the compulsory test."""
    spec = _description(root, job_id, argv=argv, wall_seconds=wall_seconds,
                        memory_mib=memory_mib, output_bytes=output_bytes, metrics=metrics)
    task = dict(id=job_id, resource=PROFILE, spec=spec)
    validate(task)
    spec.update(argv=argv.copy(), metrics=metrics.copy())
    return task


def confirm(root, task):
    """Rebuild the proposed contract from local inputs at preview and issue."""
    frozen = validate(task)
    options = {key: task["spec"][key] for key in
               ("argv", "wall_seconds", "memory_mib", "output_bytes", "metrics")}
    present = describe(root, task["id"], **options)
    _require(experiment_policy.match_job(frozen, present["spec"], task["id"]), "experiment_changed")


class _Reader:
    """Keep the TP stop/expiry checks active during a potentially large copy."""
    def __init__(self, stream, verify):
        self.stream = stream
        self.verify = verify
        self.next_check = 0
        self.stopped = None

    def read(self, n):
        if time.monotonic() >= self.next_check:
            try:
                self.verify()
            except Hold as exc:
                # copy_checked intentionally normalizes all reader errors.
                self.stopped = exc
                raise
            self.next_check = time.monotonic() + 0.25
        return self.stream.read(n)


def _snapshot(root, spec, work, verify):
    with _sources(root, spec["job_id"]) as (runtime, program, data):
        _require(os.fstat(data.fileno()).st_size == spec["input_size"], "experiment_changed")
        for stream, name, key in ((runtime, "runtime", "runtime_sha256"),
                                  (program, "program.py", "program_sha256"),
                                  (data, "input.bin", "input_sha256")):
            path = work / name
            reader = _Reader(stream, verify)
            try:
                with path.open("xb") as dest:
                    experiment_io.copy_checked(reader, dest,
                                               size=os.fstat(stream.fileno()).st_size, sha256=spec[key])
                path.chmod(0o500 if name == "runtime" else 0o400)
            except ValueError:
                if reader.stopped is not None:
                    raise reader.stopped from None
                raise Hold("experiment_changed", "experiment") from None


def _run(command, spec, verify):
    # Stdout is a bounded private artifact. Never decode it as a model response.
    output = bytearray()
    limit = spec["output_bytes"]
    verify()
    deadline = time.monotonic() + spec["wall_seconds"]
    with subprocess.Popen(command, env={}, cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True,
                          umask=0o077) as child:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                next_check = time.monotonic() + 0.05
                while True:
                    if time.monotonic() >= next_check:
                        verify()
                        next_check = time.monotonic() + 0.05
                    _require(time.monotonic() < deadline, "timeout")
                    if not selector.get_map():
                        if child.poll() is not None:
                            break
                        time.sleep(0.01)
                        continue
                    if selector.select(0.025):
                        data = os.read(child.stdout.fileno(), min(65536, limit + 1 - len(output)))
                        if not data:
                            selector.unregister(child.stdout)
                        else:
                            output.extend(data)
                            _require(len(output) <= limit, "experiment_output_limit")
                _require(child.returncode == 0, "experiment_or_isolation_failed")
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()
    return bytes(output)


@contextmanager
def _artifacts(root):
    with ExitStack() as stack:
        parent = stack.enter_context(project._directory(None, root))
        for part in (project.PRIVATE, "artifacts"):
            parent = stack.enter_context(project._directory(parent, part))
            info = os.fstat(parent)
            _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700,
                     "unsafe_experiment_registry")
        yield parent


def execute(root, task, result_name, verify):
    """Internal stage entry after a durable intent. No general command execution."""
    from .stage_runner import _command

    # Work from the frozen contract, never reopen the original sources after copying.
    validate(task)
    spec = task["spec"]
    _require(re.fullmatch(r"experiment-[0-9a-f]{64}", result_name))
    try:
        verify()
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="relay-cpu-") as tmp:
            work = Path(tmp)
            _snapshot(root, spec, work, verify)
            command = _command(work, dict(argv=[str(_RUNTIME), "-IBS", "program.py", *spec["argv"]],
                                          seconds=spec["wall_seconds"]),
                               executable=str(work / "runtime"), memory_mib=spec["memory_mib"])
            verify()
            with _artifacts(root) as parent:
                os.mkdir(result_name, 0o700, dir_fd=parent)
                os.fsync(parent)
                with project._directory(parent, result_name) as out:
                    output = _run(command, spec, verify)
                    verify()
                    count = output.count(b"\n") + int(bool(output) and not output.endswith(b"\n"))
                    totals = dict(count=count, progress=100, passed=True)
                    selected = experiment_io.summary({k: totals[k] for k in spec["metrics"]}, spec["metrics"])
                    project._create(out, "output.partial", output)
                    verify()
                    os.rename("output.partial", "output.bin", src_dir_fd=out, dst_dir_fd=out)
                    os.fsync(out)
                    return selected
    except (ValueError, OSError, subprocess.SubprocessError):
        raise Hold("experiment_unverified", "experiment") from None
