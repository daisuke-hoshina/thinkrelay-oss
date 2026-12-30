"""Publish local packets once and describe the separately confirmed delivery state."""

import os
import stat

from .validation import Hold, identifier


_STATE_LABELS = {
    "pending": "Hubの受領待ち",
    "taking_request": "Hubの受領確認待ち",
    "answered": "返信あり・回収待ち",
    "taking_reply": "返信の受領確認待ち",
    "collected": "回収済み",
    "stop_requested": "停止連絡の受領待ち",
    "taking_stop": "停止連絡の確認待ち",
    "stop_received": "停止連絡を受領",
    "stop_confirmed": "停止を照合済み",
}
_ACTIVITY_LABELS = {
    None: "受領済み・進行状況未確認",
    "approval_wait": "本人の承認待ち",
    "working": "作業中",
}


def handoff_label(state: str, *, activity: str | None = None, expired: bool = False) -> str:
    """Use only independently confirmed activity for this request. A deadline
    concerns starting work and says nothing about whether it has stopped.
    """
    if type(state) is not str or (state != "received" and state not in _STATE_LABELS):
        raise ValueError("invalid state")
    if activity is not None and (type(activity) is not str or activity not in _ACTIVITY_LABELS):
        raise ValueError("invalid activity")
    if type(expired) is not bool:
        raise ValueError("invalid expiry flag")
    if state != "received":
        return _STATE_LABELS[state]
    if expired:
        return "開始期限経過・返信未着"
    return _ACTIVITY_LABELS[activity]


def _check_packet(folder, name, payload):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=folder), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_nlink != 2
                or info.st_size != len(payload) or stream.read(len(payload) + 1) != payload):
            raise Hold("handoff_conflict", "packet")
        return info.st_dev, info.st_ino


def deliver_once(directory, stage, payload):
    """Use a private, durable inbox per run. The receiver must leave both names intact.

    True means newly published, False means the same packet is already visible.
    Neither result confirms receipt or completion. The caller authenticates the
    directory and includes the request and target identities in the payload.
    """
    if not identifier(stage) or type(payload) is not bytes or not payload:
        raise Hold("invalid_handoff", "packet")
    intent, visible = stage + ".intent", stage + ".json"
    try:
        folder = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(folder)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise Hold("unsafe_handoff", "directory")
            try:
                fd = os.open(intent, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600,
                             dir_fd=folder)
            except FileExistsError:
                first = _check_packet(folder, intent, payload)
                if first != _check_packet(folder, visible, payload):
                    raise Hold("handoff_conflict", "packet")
                return False
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(fd)
            os.fsync(folder)
            os.link(intent, visible, src_dir_fd=folder, dst_dir_fd=folder,
                    follow_symlinks=False)
            os.fsync(folder)
            return True
        finally:
            os.close(folder)
    except OSError:
        raise Hold("handoff_unconfirmed", "packet") from None
