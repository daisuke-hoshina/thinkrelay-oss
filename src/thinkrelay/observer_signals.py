"""Optional producer hints for watch. These files have no execution authority."""

from contextlib import contextmanager
import errno
import os

from . import project
from .validation import Refusal


_OWNER = "observer-owner"


@contextmanager
def active(fd):
    """Keep a separate advisory signal while executing, released even on process death."""
    marker = None
    try:
        try:
            if not project._entry(fd, _OWNER):
                project._create(fd, _OWNER, b"")
            if project._read(fd, _OWNER, private=True) == b"":
                marker = os.open(_OWNER, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                os.lockf(marker, os.F_TLOCK, 0)
        except (OSError, Refusal):
            pass
        yield
    finally:
        if marker is not None:
            os.close(marker)


def running(fd):
    """Query another process's lock without acquiring it. None means no usable signal."""
    if not project._entry(fd, _OWNER):
        return None
    if project._read(fd, _OWNER, private=True) != b"":
        return None
    marker = os.open(_OWNER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        try:
            os.lockf(marker, os.F_TEST, 0)
        except OSError as error:
            return True if error.errno in (errno.EACCES, errno.EAGAIN) else None
        return False
    finally:
        os.close(marker)
