"""Local CPU checks only. No model, shell, GPU device, checkout or output forwarding."""

import os
from pathlib import Path
import subprocess
import tempfile
import time

from .stage_policy import require
from .validation import Hold


def _command(folder, task, *, executable=None, memory_mib=512):
    # The owner trusts the host OS runtime. No /usr/local, home, /etc, repo or device mounts.
    return [
        "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
        "--new-session", "--die-with-parent", "--cap-drop", "ALL", "--clearenv",
        "--ro-bind", "/usr/lib", "/usr/lib", "--ro-bind", "/usr/lib64", "/usr/lib64",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--ro-bind", "/usr/bin/prlimit", "/usr/bin/prlimit",
        "--ro-bind", executable or os.path.realpath(task["argv"][0]), task["argv"][0],
        "--setenv", "HOME", "/nonexistent", "--setenv", "LANG", "C.UTF-8",
        "--dev", "/dev", "--proc", "/proc", "--size", "8388608", "--tmpfs", "/tmp",
        "--ro-bind", str(folder), "/work", "--chdir", "/work", "--remount-ro", "/",
        # Set process limits inside the new namespace. Applying nproc on the
        # host would count unrelated processes before bwrap could even start.
        "--", "/usr/bin/prlimit", "--core=0", "--as=" + str(memory_mib << 20), "--fsize=1048576",
        "--nproc=1", "--nofile=64", "--cpu=" + str(task["seconds"]), "--", *task["argv"]]


def execute(task, files, verify, *, sensor=None):
    """A synthetic sensor never grants device access. Only the owned child is killed."""
    def guard():
        verify()
        if task["resource"] == "mock_gpu":
            require(sensor is not None and sensor() is True, "resource_busy_or_unknown")

    require(set(files) == set(task["files"]), "read_out_of_scope")
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="relay-stage-") as tmp:
        folder = Path(tmp)
        for name, data in files.items():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as handle:
                handle.write(data)
        command = _command(folder, task)
        guard()
        start = time.monotonic()
        try:
            child = subprocess.Popen(command, env={}, cwd="/", stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     close_fds=True, start_new_session=True, umask=0o077)
        except OSError:
            raise Hold("isolation_unverified", "stage") from None
        try:
            while True:
                guard()
                elapsed = time.monotonic() - start
                require(elapsed < task["seconds"], "timeout")
                if child.poll() is not None:
                    require(child.returncode == 0, "check_or_isolation_failed")
                    return int(elapsed * 1000)
                time.sleep(0.05)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()
