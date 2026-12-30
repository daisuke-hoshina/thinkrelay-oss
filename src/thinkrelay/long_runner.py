"""Supervise one or two fixed CPU payloads in separate private namespaces.

No process discovery. Only Popen handles created here are waited on or killed.
The parent brokers bounded pipes. No model receives the pipe contents.
"""
from contextlib import contextmanager, ExitStack
import os
import selectors
import subprocess
import threading
import time

from . import experiment_guard
from .experiment import _require


def _spawn(work, spec, role, seconds, memory_mib):
    # The short-job runner also imports stage_policy. Keep policy loading
    # independent of the order in which a fresh installation imports modules.
    from .stage_runner import _command
    command = _command(
        work, dict(argv=["/usr/bin/python3", "-IBS", "program.py", role, *spec["argv"]],
                   seconds=seconds), executable=str(work / "runtime"), memory_mib=memory_mib)
    return subprocess.Popen(command, env={}, cwd="/", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True,
                            umask=0o077, bufsize=0)


def _monitor(mode, sensor):
    # A CPU-only job has no GPU device or reservation. mock_gpu is test-only.
    if mode == "cpu":
        return "free", True
    try:
        status, timestamp = sensor()
        return status, (type(timestamp) in (int, float) and 0 <= time.monotonic() - timestamp <= 0.5)
    except Exception:
        return "unknown", False


class _Channel:
    """Nonblocking worker/simulator duplex. A single budget covers both outputs."""

    def __init__(self, selector, children, budget):
        self.selector = selector
        self.children = children
        self.paired = len(children) == 2
        self.result = bytearray()
        self.finished = not self.paired
        self.line = bytearray()
        self.queue = [bytearray(), bytearray()]
        self.consumed = 0
        self.budget = budget
        for i, child in enumerate(children):
            os.set_blocking(child.stdout.fileno(), False)
            os.set_blocking(child.stdin.fileno(), False)
            selector.register(child.stdout, selectors.EVENT_READ, i)
        if not self.paired:
            children[0].stdin.close()

    def send(self, index, data):
        pipe = self.children[index].stdin
        _require(not pipe.closed, "job_channel_closed")
        if not self.queue[index]:
            self.selector.register(pipe, selectors.EVENT_WRITE, index)
        self.queue[index].extend(data)

    def worker(self, data):
        # Only paired jobs use framing: zero or more ?request\n records, then
        # ! followed by opaque private output (or a checkpoint on exit 75).
        if self.finished:
            self.result.extend(data)
            return
        self.line.extend(data)
        while self.line:
            if self.line.startswith(b"!"):
                self.finished = True
                self.result.extend(self.line[1:])
                self.line.clear()
                if not self.queue[1]:
                    self.children[1].stdin.close()
                return
            _require(self.line.startswith(b"?"), "job_protocol")
            end = self.line.find(b"\n")
            if end < 0:
                return
            self.send(1, self.line[1:end + 1])
            del self.line[:end + 1]

    def pump(self):
        if not self.selector.get_map():
            time.sleep(0.01)
            return
        for key, mask in self.selector.select(0.025):
            pipe, index = key.fileobj, key.data
            if mask & selectors.EVENT_WRITE:
                pending = self.queue[index]
                n = pipe.write(memoryview(pending)[:65536])
                if n:
                    del pending[:n]
                if not pending:
                    self.selector.unregister(pipe)
                    if self.finished or self.children[1 - index].stdout.closed:
                        pipe.close()
                continue
            chunk = pipe.read(min(65536, 1 + self.budget - self.consumed))
            if chunk is None:
                continue
            if not chunk:
                self.selector.unregister(pipe)
                pipe.close()
                if self.paired and not self.queue[1 - index]:
                    self.children[1 - index].stdin.close()
                continue
            self.consumed += len(chunk)
            _require(self.consumed <= self.budget, "experiment_output_limit")
            if index == 0:
                self.worker(chunk)
            else:
                self.send(0, chunk)


@contextmanager
def _watchdog(children, deadline):
    """Stop this run even if a trusted local monitor or journal check stalls."""
    heartbeat = time.monotonic()
    done = threading.Event()
    failed = threading.Event()

    def pulse():
        nonlocal heartbeat
        now = time.monotonic()
        _require(now < deadline, "timeout")
        _require(not failed.is_set() and now - heartbeat < 1, "job_monitor_unavailable")
        heartbeat = now

    def watch():
        while not done.wait(0.05):
            now = time.monotonic()
            if now >= deadline or now - heartbeat >= 1:
                failed.set()
                for child in children.copy():
                    if child.poll() is None:
                        child.kill()
                return

    watcher = threading.Thread(target=watch, name="local-job-watchdog", daemon=True)
    watcher.start()
    try:
        yield pulse
    finally:
        done.set()
        watcher.join()


def run(work, spec, verify, sensor):
    """Partition hard CPU/address-space limits. Verify wall time and I/O globally."""
    count = spec["processes"]
    # Linux prlimit takes whole CPU seconds. Keep total reservation strictly below
    # the approved ceiling. No borrowing a peer's unused share or guessing usage.
    cpu = (spec["cpu_seconds"] - 1) // count
    memory = spec["memory_mib"] // count
    limits = dict(wall_ms=spec["wall_seconds"] * 1000, cpu_ms=spec["cpu_seconds"] * 1000,
                  memory_bytes=spec["memory_mib"] << 20, output_bytes=spec["output_bytes"],
                  processes=count)
    children = []
    start = time.monotonic()
    next_check = start

    def check(consumed, *, force=False):
        nonlocal next_check
        if force or time.monotonic() >= next_check:
            verify()
            next_check = time.monotonic() + 0.2
        gpu, fresh = _monitor(spec["monitor"], sensor)
        pulse()
        wall = int((time.monotonic() - start) * 1000)
        # Use conservative reservations for the two kernel-enforced resources.
        # These values are not telemetry and are never reported as measurements.
        sample = dict(wall_ms=wall, cpu_ms=cpu * count * 1000, memory_bytes=memory * count << 20,
                      output_bytes=consumed, processes=len(children), gpu=gpu,
                      authorized=True, fresh=fresh, confined=True)
        action = experiment_guard.decide(limits, sample, phase="running" if children else "before")
        _require(action == ("continue" if children else "start"),
                 "timeout" if wall >= limits["wall_ms"] else "resource_busy_or_unknown")

    with ExitStack() as stack, _watchdog(children, start + spec["wall_seconds"]) as pulse:
        try:
            for role in ("worker", "simulator")[:count]:
                check(0, force=True)
                child = _spawn(work, spec, role, cpu, memory)
                children.append(child)
                stack.enter_context(child)
            selector = stack.enter_context(selectors.DefaultSelector())
            channel = _Channel(selector, children, limits["output_bytes"])
            while True:
                check(channel.consumed)
                channel.pump()
                pulse()
                codes = [p.poll() for p in children]
                _require(codes[0] in (None, 0, 75) and all(c in (None, 0) for c in codes[1:]),
                         "experiment_or_isolation_failed")
                if None not in codes and not selector.get_map():
                    break
            check(channel.consumed, force=True)
            _require(channel.finished and not any(channel.queue), "job_protocol")
            paused = codes[0] == 75
            _require(not paused or channel.result, "checkpoint_incomplete")
            return paused, bytes(channel.result)
        finally:
            # A separate --die-with-parent PID namespace per payload. No pkill,
            # PID matching by name or signalling a shared process group.
            for child in children:
                if child.poll() is None:
                    child.kill()
            for child in children:
                child.wait()
