"""Exchange synthetic decisions with trusted local sessions on one host.

The caller selects the sessions. Tickets bind replies to a single prompt,
not to an operating-system identity. No submitted code is executed here.
"""

from contextlib import contextmanager
import json
import os
import re
import stat
from threading import Event
from time import monotonic
from uuid import uuid4

from .validation import Hold, fields


def _publish(folder, stage, data):
    # Publish a complete document, never opening an existing path for writing.
    name = stage + ".request.json"
    pending = name + ".part"
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(data, stream, allow_nan=False)
    os.link(pending, name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
    os.unlink(pending, dir_fd=folder)


def _reply(folder, stage, ticket, decode):
    fd = os.open(stage + ".reply.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                 dir_fd=folder)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid()):
            raise Hold("unsafe_demo_reply", stage)
        if info.st_size > 65536:
            raise Hold("oversized_demo_reply", stage)
        data = os.read(fd, 65537)
    finally:
        os.close(fd)
    if len(data) != info.st_size:
        raise Hold("incomplete_demo_reply", stage)
    message = decode(data, stage)
    fields(message, stage, "stage", "ticket", "answer")
    if (message["stage"] != stage or message["ticket"] != ticket
            or not isinstance(message["answer"], dict)):
        raise Hold("invalid_demo_reply", stage)
    return message["answer"]


@contextmanager
def session_exchange(name, decode, *, timeout=600):
    """Open a fresh mailbox before the demo changes its working directory."""
    if name is None:
        yield None
        return
    if not re.fullmatch(r"demo-[a-zA-Z0-9_-]{1,64}", name):
        raise Hold("invalid_demo_mailbox", "exchange")
    try:
        os.mkdir(name, mode=0o700)
        folder = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise Hold("unavailable_demo_mailbox", "exchange") from None
    cancelled = Event()

    def exchange(stage, payload):
        if cancelled.is_set() or stage not in ("aggregate", "tests", "review1", "fix", "review2"):
            raise Hold("invalid_demo_stage", "exchange")
        try:
            ticket = uuid4().hex
            _publish(folder, stage, dict(stage=stage, ticket=ticket, payload=payload))
            deadline = monotonic() + timeout
            while not cancelled.is_set() and monotonic() < deadline:
                try:
                    return _reply(folder, stage, ticket, decode)
                except FileNotFoundError:
                    cancelled.wait(0.1)
            raise Hold("missing_demo_reply", stage)
        except (OSError, Hold) as exc:
            cancelled.set()
            if isinstance(exc, Hold):
                raise
            raise Hold("unreadable_demo_reply", stage) from None

    try:
        yield exchange
        if cancelled.is_set():
            raise Hold("incomplete_demo_exchange", "exchange")
    finally:
        cancelled.set()
        os.close(folder)
