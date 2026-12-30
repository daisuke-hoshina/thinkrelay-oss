"""Linux host for a single authorized arithmetic demo, never a model launcher.

The desktop working directory contains only the relay executable and a socket.
The host supplies two explicitly joined clients. No registration, approval or
automatic retry occurs here. A session fingerprint filters accidental mixups,
not a malicious local process or a forged environment.
"""
from contextlib import contextmanager
import hmac
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import time

from thinkrelay import mailbox


def check(ok):
    if not ok:
        raise ValueError("pilot_hold")


@contextmanager
def endpoint(folder):
    info = folder.lstat()
    check(folder.resolve() == folder and stat.S_ISDIR(info.st_mode)
          and stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.getuid())
    check(set(folder.iterdir()) == {folder / "relay"})
    relay = folder / "relay"
    info = relay.lstat()
    check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
          and stat.S_IMODE(info.st_mode) == 0o700
          and relay.read_bytes() == Path(__file__).with_name("relay").read_bytes())
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server:
        path = folder / ".relay.sock"
        server.bind(str(path))
        saved = path.lstat()
        try:
            path.chmod(0o600)
            server.listen(1)
            yield server
        finally:
            if os.path.samestat(saved, path.lstat()):
                path.unlink()


@contextmanager
def contact(server, until):
    # Exactly one connection per step. Unexpected callers stop the pilot.
    left = until - time.monotonic()
    check(left > 0)
    server.settimeout(left)
    conn, _ = server.accept()
    with conn:
        conn.settimeout(min(8, left))
        _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        check(uid == os.getuid())
        parts = conn.recv(128).decode("ascii").split(" ")
        check(re.fullmatch("[0-9a-f]{64}", parts[0]) and time.monotonic() < until)
        yield conn, parts[0], parts[1:]


def serve(server, prepare, request_id, numbers, checks, seconds=180, *, recheck=None):
    """prepare(fingerprint) returns (root, tp, hub) after a separate opt-in.

    A lost delivery leaves a claim in the durable mailbox. Never send its
    contents a second time, including after a failed client acknowledgement.
    """
    check(type(checks) is int and checks in (1, 2) and 1 <= seconds <= 600)
    check(len(numbers) == 2 and all(type(n) is int and 10 <= n <= 99 for n in numbers))
    deadline = time.monotonic() + seconds

    def job(actor, action, **fields):
        if recheck is not None:
            recheck()
        check(time.monotonic() < deadline)
        response = mailbox.execute(root, action, dict(actor, request_id=request_id, **fields))
        check(not response["launch_authorized"] and not response.get("duplicate"))
        return response

    with contact(server, deadline) as (client, sender, args):
        check(args == ["listen"])
        root, tp, hub = prepare(sender)
        check(hmac.compare_digest(hub["session_id"], sender))
        payload = json.dumps(list(numbers))
        check(job(tp, "request", text=payload)["status"] == "pending")
        delivery = job(hub, "take")
        check(delivery["kind"] == "request" and delivery["text"] == payload)
        a, b = json.loads(delivery["text"])
        if recheck is not None:
            recheck()
        client.sendall(f"SUM {a} {b} CHECKS {checks}".encode())
        check(client.recv(16) == b"SEEN")
        check(job(hub, "ack", receipt=delivery["receipt"])["status"] == "received")
        client.sendall(b"ACCEPTED")

    with contact(server, deadline) as (client, peer, args):
        check(hmac.compare_digest(sender, peer))
        check(len(args) == checks + 1 and args[0] == "reply")
        check(all(re.fullmatch(r"[1-9][0-9]{1,2}", s) for s in args[1:]))
        check(job(hub, "reply", text=" ".join(args[1:]))["status"] == "answered")
        delivery = job(tp, "take")
        check(delivery["kind"] == "reply" and delivery["text"] == " ".join(args[1:]))
        correct = delivery["text"].split() == [str(a + b)] * checks
        check(job(tp, "ack", receipt=delivery["receipt"])["status"] == "collected")
        client.sendall(b"COLLECTED")
    return dict(state="collected", correct=correct, checks=checks,
                external_identity_verified=False, subagents_verified=False)
