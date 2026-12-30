"""Simulate two writers' update styles on one generated file while two CLIs are idle."""

from contextlib import ExitStack
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time

from .native_runtime import _HOME, _command, _peer, _require
from .runtime_sources import CLI, file_generation as _generation


def _verify_source(path, stream, expected):
    _require(_generation(path.lstat()) == _generation(os.fstat(stream.fileno())) == expected,
             "native_fixture_changed")


def _observe(tool, process):
    """Inside the namespace. Only the controller, never the CLI, sees the stage bytes."""
    path = _HOME / CLI[tool][1]
    initial = _generation(path.stat())
    for signal, expected in ((b"0", b"{}"), (b"1", b"{ }"), (b"2", b"{ }")):
        if signal != b"0":
            _require(sys.stdin.buffer.read(1) == signal, "native_probe_unverified")
        _peer(process, tool)
        info = path.stat()
        _require(_generation(info)[:2] == initial[:2] and not path.is_symlink()
                 and os.statvfs(path).f_flag & os.ST_RDONLY and path.read_bytes() == expected,
                 "native_fixture_unverified")
        _require((info.st_nlink == 0) == (signal == b"2"), "native_fixture_unverified")
        os.write(1, signal)


def _barrier(children, step, deadline):
    if step:
        for child in children:
            child.stdin.write(step)
            child.stdin.flush()
    for child in children:
        remaining = deadline - time.monotonic()
        _require(remaining > 0 and select.select([child.stdout], [], [], remaining)[0]
                 and child.stdout.read(1) == (step or b"0"), "native_probe_unverified")


def _stop(process):
    if process.poll() is None:
        process.kill()


def run(tool, binary_fd):
    """Host side. The caller cannot supply an input path or credential contents."""
    with tempfile.TemporaryDirectory(dir="/tmp") as directory, ExitStack() as stack:
        path = Path(directory) / "fixture"
        path.write_bytes(b"{}")
        source = stack.enter_context(path.open("rb"))
        flags = (binary_fd, source.fileno())
        args = _command(tool, binary_fd, mode="rotation", fixture_fd=source.fileno())
        before = _generation(path.stat())
        deadline = time.monotonic() + 40
        children = []
        for _ in range(2):
            child = stack.enter_context(subprocess.Popen(
                args, pass_fds=flags, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env={}, cwd="/", bufsize=0))
            stack.callback(_stop, child)
            children.append(child)
        _barrier(children, None, deadline)
        _verify_source(path, source, before)

        # Same inode: both read-only mounts see the changed bytes.
        path.write_bytes(b"{ }")
        changed = _generation(path.stat())
        _require(changed != before and changed[:2] == before[:2], "native_fixture_unverified")
        _barrier(children, b"1", deadline)
        _verify_source(path, source, changed)

        # Replacement: both mounts still point to the unlinked old inode.
        replacement = path.with_name("new")
        replacement.write_bytes(b"{  }")
        os.replace(replacement, path)
        _require(_generation(path.stat())[:2] != changed[:2], "native_fixture_unverified")
        _barrier(children, b"2", deadline)
        for child in children:
            output, _ = child.communicate(timeout=max(0.01, deadline - time.monotonic()))
            _require(child.returncode == 0 and output == b"initialized\n", "native_probe_unverified")
        _require(path.read_bytes() == b"{  }" and source.read() == b"{ }", "native_fixture_changed")
