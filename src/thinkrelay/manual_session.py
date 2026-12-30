"""Linux lifetime and single-listener checks for a manually opened Code session.

Only inspect process identity, never command history, environment or login data.
The anchor supplements the existing registration proofs and conversation id.
"""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat

from .validation import Hold

PROCESS_ADVICE = ("Hub の生存を確認できません。再招待や再送をせず、"
                  "Hub と同じホスト・PID 名前空間で接続を確認してください。")


def _namespace(pid):
    ns = (Path("/proc") / str(pid) / "ns/pid").stat()
    return [ns.st_dev, ns.st_ino]


def _view():
    # An inherited procfs may still be showing PIDs from the outer namespace.
    if os.readlink("/proc/self") != str(os.getpid()):
        raise ValueError()
    return _namespace("self")


def _identity(pid):
    if type(pid) is not int or pid <= 1:
        raise ValueError()
    base = Path("/proc") / str(pid)
    if base.stat().st_uid != os.geteuid():
        raise ValueError()
    fields = (base / "stat").read_bytes().rsplit(b") ", 1)[1].split()
    if fields[0] in (b"Z", b"X", b"x"):
        raise ValueError()
    return int(fields[1]), int(fields[19])


def process(pid):
    """Pin a process instance, including reboot, PID reuse and exec boundaries."""
    try:
        _, start = _identity(pid)
        base = Path("/proc") / str(pid)
        namespace = _view()
        if _namespace(pid) != namespace:
            return None
        executable = (base / "exe").stat()
        name = (base / "comm").read_text().strip()
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        if boot and _identity(pid)[1] == start:
            return dict(pid=pid, start=start, boot=boot, name=name,
                        device=executable.st_dev, inode=executable.st_ino, pid_namespace=namespace)
    except (OSError, ValueError, IndexError):
        pass
    return None


def matches(anchor, current):
    if not isinstance(anchor, dict) or not isinstance(current, dict):
        return False
    # Pre-beta anchors can still prove a visible match, never an invisible exit.
    if "pid_namespace" not in anchor:
        current = {k: v for k, v in current.items() if k != "pid_namespace"}
    return current == anchor


def alive(anchor):
    return isinstance(anchor, dict) and matches(anchor, process(anchor.get("pid")))


def ended(anchor):
    """Require positive evidence of exit. Inaccessible process data is inconclusive."""
    try:
        pid = anchor["pid"]
        if (type(pid) is not int or pid <= 1 or not anchor["boot"]
                or anchor.get("pid_namespace") != _view()):
            return False
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        if boot and boot != anchor["boot"]:
            return True
        if not boot or not process(os.getpid()):
            return False
        try:
            raw = (Path("/proc") / str(pid) / "stat").read_bytes()
        except FileNotFoundError:
            # A filtered /proc can hide a live process even in the same view.
            # A pidfd lookup never signals or waits for the other process.
            if not hasattr(os, "pidfd_open"):
                return False
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                return True
            os.close(fd)
            return False
        fields = raw.rsplit(b") ", 1)[1].split()
        return fields[0] in (b"Z", b"X", b"x") or int(fields[19]) != anchor["start"]
    except (KeyError, TypeError, OSError, ValueError, IndexError):
        return False


def claude_parent(child=None):
    """Find the Code process above the launcher, not the app shared by all tabs."""
    pid = os.getpid() if child is None else child
    try:
        for _ in range(5):
            pid, _ = _identity(pid)
            anchor = process(pid)
            if not anchor:
                break
            if anchor["name"] == "claude":
                return anchor
            if anchor["name"] not in ("bash", "sh", "zsh", "dash", "fish"):
                break
    except (OSError, ValueError, IndexError):
        pass
    return None


def active(data):
    hub = data["roles"].get("hub", {})
    link = hub.get("manual_session", {})
    parent = link.get("process")
    if (link.get("partner") != data["roles"].get("thinking_partner", {}).get("id")
            or link.get("hub") != hub.get("id") or parent != hub.get("manual_parent")):
        raise Hold("hub_process_unverified", "manual")
    if alive(parent):
        return True
    if ended(parent):
        return False
    raise Hold("hub_process_unverified", "manual")


@contextmanager
def listener(folder, name, *, probe=False):
    """One advisory lock per invitation. The kernel releases it on exit."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise Hold("unsafe_listener", "manual")
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if probe else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            if not probe:
                raise Hold("already_listening", "manual") from None
            yield True
        else:
            yield False
