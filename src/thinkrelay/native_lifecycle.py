"""Cooperative login-owner barrier for the offline Native lab (local Linux only).

The private directory contains empty markers only. The owner holds the manager
lock for its lifetime and a separate lock on a fresh marker while accepting.
Receivers hold a shared directory lock through the final ledger write. No
credential, provider event, or login operation is inferred from these locks.
"""

from contextlib import contextmanager, ExitStack
import fcntl
import os
from pathlib import Path
import re
import secrets
import stat
from threading import Lock

from .adapter import digest, encode
from .runtime_sources import file_generation
from .validation import Hold


def _check(ok, reason="native_owner_unavailable"):
    if not ok:
        raise Hold(reason, "native")


def _open(stack, path, *, parent=None, flags=0):
    fd = os.open(path, flags | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600,
                 dir_fd=parent)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    _check(info.st_uid == os.geteuid())
    if parent is None:
        _check(info.st_mode == stat.S_IFDIR | 0o700)
    else:
        _check(info.st_mode == stat.S_IFREG | 0o600 and info.st_size == 0 and info.st_nlink == 1)
    return fd


def _lock(fd, mode):
    fcntl.flock(fd, mode | fcntl.LOCK_NB)


def _require_exclusive_holder(fd):
    try:
        _lock(fd, fcntl.LOCK_SH)
    except BlockingIOError:
        return  # Other readers' shared locks cannot stand in for the owner.
    raise Hold("native_owner_unavailable", "native")


def _marker(directory):
    entries = set(os.listdir(directory))
    _check("manager" in entries)
    entries.remove("manager")
    if not entries:
        return None
    name = entries.pop()
    _check(not entries and re.fullmatch("live-[0-9a-f]{64}", name))
    return name


class Intake:
    """Read-only side. Reopen for each lease, including on the same process."""

    def __init__(self, folder: Path):
        self.folder = folder

    @contextmanager
    def lease(self):
        with ExitStack() as stack:
            try:
                directory = _open(stack, self.folder, flags=os.O_DIRECTORY)
                _lock(directory, fcntl.LOCK_SH)
                name = _marker(directory)
                _check(name)
                manager = _open(stack, "manager", parent=directory)
                active = _open(stack, name, parent=directory)
                _require_exclusive_holder(manager)
                _require_exclusive_holder(active)
                generation = digest(encode([name, file_generation(os.fstat(active))]))
            except OSError:
                raise Hold("native_owner_unavailable", "native") from None
            yield generation

    def generation(self):
        with self.lease() as value:
            return value


def _refresh(directory, manager, publication, check):
    previous = _marker(directory)
    if previous:
        # Never take EX on a previous generation, even after a crash.
        with ExitStack() as stale:
            old = _open(stale, previous, parent=directory)
            _lock(old, fcntl.LOCK_SH)
            os.unlink(previous, dir_fd=directory)
    try:
        ready = check()
    except OSError:
        raise Hold("native_update_unverified", "native") from None
    _check(ready is True, "native_update_unverified")
    _check(os.fstat(manager).st_nlink == 1 and _marker(directory) is None)
    name = "live-" + secrets.token_hex(32)
    active = _open(publication, name, parent=directory, flags=os.O_CREAT | os.O_EXCL)
    _lock(active, fcntl.LOCK_EX)


@contextmanager
def manage(folder: Path):
    """Start closed. Call refresh(check) explicitly at startup and on each change.

    Closing the publication lock first blocks new arrivals even when draining
    fails. A busy owner must retry the barrier, never the in-flight receipt.
    """
    with ExitStack() as stack:
        try:
            directory = _open(stack, folder, flags=os.O_DIRECTORY)
            if os.listdir(directory):
                _marker(directory)
            manager = _open(stack, "manager", parent=directory, flags=os.O_CREAT)
            _lock(manager, fcntl.LOCK_EX)
        except OSError:
            raise Hold("native_owner_unavailable", "native") from None
        publication = stack.enter_context(ExitStack())
        updating = Lock()
        running = True

        def refresh(check):
            _check(updating.acquire(blocking=False))
            try:
                _check(running)
                publication.close()
                try:
                    _lock(directory, fcntl.LOCK_EX)
                except BlockingIOError:
                    raise Hold("native_receipts_inflight", "native") from None
                try:
                    _refresh(directory, manager, publication, check)
                finally:
                    fcntl.flock(directory, fcntl.LOCK_UN)
            except OSError:
                publication.close()
                raise Hold("native_owner_unavailable", "native") from None
            finally:
                updating.release()

        try:
            yield refresh
        finally:
            with updating:
                running = False
