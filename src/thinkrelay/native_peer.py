"""Recognize a previously started fixture. No endpoint, PID or home is accepted from users."""

import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import subprocess
import time

from . import codex_adapter, project
from .cli import _decode
from .native_runtime import _HOME, _JOB, _PINS, _peer, _require
from .validation import Hold

_FAILURE = "native_unverified_peer"
_SOCKET = Path("/tmp/thinkrelay.sock")


def _match_record(data, session, pid, start, domain):
    _require(type(data) is dict and type(data.get("pid")) is int and data["pid"] == pid
             and data.get("sessionId") == session and data.get("cwd") == str(_JOB)
             and data.get("version") == _PINS["claude-code"][0]
             and str(data.get("procStart")) == start and data.get("pidDomain") == domain, _FAILURE)


def session_record(process, session):
    """Cross-check the exact PID record only. Never list sessions or read a transcript."""
    _peer(process, "claude-code")
    proc = Path("/proc", str(process.pid))
    # Field 22 follows the process name, which itself may contain parentheses.
    start = (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
    domain = "linux::" + os.readlink(proc / "ns/pid")
    with project._directory(None, _HOME / ".claude") as home, project._directory(home, "sessions") as fd:
        info = os.fstat(fd)
        _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700, _FAILURE)
        name = str(process.pid) + ".json"
        raw = project._read(fd, name, private=True)
        _match_record(_decode(raw, "connect"), session, process.pid, start, domain)
        _require(raw == project._read(fd, name, private=True), _FAILURE)
    _peer(process, "claude-code")


class _SocketClient(codex_adapter._Server):
    """Bounded RFC 6455 subset for the pinned, local app-server in an offline namespace."""

    def __init__(self, process, channel):
        self.process = process
        self.channel = channel
        self._setup_rpc(8)
        self._upgrade()

    def _take(self, count):
        data = bytearray()
        self.received += count
        _require(self.received <= codex_adapter._MAX_STREAM, _FAILURE)
        while len(data) < count:
            remaining = self.deadline - time.monotonic()
            _require(remaining > 0, _FAILURE)
            self.channel.settimeout(remaining)
            part = self.channel.recv(count - len(data))
            _require(part, _FAILURE)
            data.extend(part)
        return bytes(data)

    def _upgrade(self):
        key = base64.b64encode(os.urandom(16))
        request = (b"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   b"Sec-WebSocket-Key: " + key + b"\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.channel.sendall(request)
        header = bytearray()
        while not header.endswith(b"\r\n\r\n"):
            _require(len(header) < 4096, _FAILURE)
            header.extend(self._take(1))
        lines = bytes(header).split(b"\r\n")
        _require(lines[0] == b"HTTP/1.1 101 Switching Protocols", _FAILURE)
        fields = {}
        for line in lines[1:-2]:
            name, sep, value = line.partition(b":")
            _require(sep and name.lower() not in fields, _FAILURE)
            fields[name.lower()] = value.strip()
        accept = hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11", usedforsecurity=False)
        _require(fields.get(b"connection", b"").lower() == b"upgrade"
                 and fields.get(b"upgrade", b"").lower() == b"websocket"
                 and fields.get(b"sec-websocket-accept") == base64.b64encode(accept.digest())
                 and not {b"sec-websocket-extensions", b"sec-websocket-protocol"} & fields.keys(), _FAILURE)

    def _send_frame(self, opcode, body):
        _require(len(body) <= 65535, _FAILURE)
        size = bytes([128 + len(body)]) if len(body) < 126 else b"\xfe" + struct.pack("!H", len(body))
        mask = os.urandom(4)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(body))
        self.channel.sendall(bytes([opcode]) + size + mask + masked)

    def send(self, **message):
        _require(message.get("method") in {"initialize", "initialized", "config/read", "hooks/list",
                                           "thread/start", "thread/loaded/list", "thread/read"}, _FAILURE)
        self._send_frame(0x81, json.dumps(dict(jsonrpc="2.0", **message)).encode())

    def read(self):
        while True:
            code, count = self._take(2)
            _require(code in (0x81, 0x89) and count < 128, _FAILURE)
            if code == 0x89:
                _require(count <= 125, _FAILURE)
                self._send_frame(0x8A, self._take(count))
                continue
            if count in (126, 127):
                minimum = 126 if count == 126 else 65536
                count = int.from_bytes(self._take(2 if count == 126 else 8), "big")
                _require(minimum <= count <= codex_adapter._MAX_LINE, _FAILURE)
            return self._decode(self._take(count).decode("utf-8"))


def _endpoint():
    # This pinned build publishes a link into its per-UID private socket directory.
    uid = os.geteuid()
    link = _SOCKET.lstat()
    _require(stat.S_ISLNK(link.st_mode) and link.st_uid == uid, _FAILURE)
    path = Path(os.readlink(_SOCKET))
    _require(path.parent == _SOCKET.parent / f"codex-daemon-{uid}"
             and re.fullmatch("[0-9a-f]{64}", path.name), _FAILURE)
    parent = path.parent.lstat()
    _require(parent.st_mode == (stat.S_IFDIR | 0o700) and parent.st_uid == uid, _FAILURE)
    sock = path.lstat()
    _require(sock.st_mode == (stat.S_IFSOCK | 0o600) and sock.st_uid == uid, _FAILURE)
    return path, tuple((s.st_dev, s.st_ino, s.st_ctime_ns) for s in (link, parent, sock))


@contextmanager
def connection(process):
    _peer(process, "codex")
    endpoint = _endpoint()
    with socket.socket(socket.AF_UNIX) as channel:
        channel.settimeout(4)
        channel.connect(str(endpoint[0]))
        creds = channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid, uid, _ = struct.unpack("3i", creds)
        _require((pid, uid) == (process.pid, os.geteuid()) and _endpoint() == endpoint, _FAILURE)
        yield _SocketClient(process, channel)
        _require(_endpoint() == endpoint, _FAILURE)
    _peer(process, "codex")


@contextmanager
def listener():
    _require(not os.path.lexists(_SOCKET), _FAILURE)
    args = codex_adapter._server_args() + ["--listen", "unix://" + str(_SOCKET)]
    with subprocess.Popen(args, cwd=_JOB, env=codex_adapter._ENV.copy(), stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            deadline = time.monotonic() + 6
            while not _SOCKET.is_socket():
                if time.monotonic() >= deadline or process.poll() is not None:
                    raise Hold(_FAILURE, "native")
                time.sleep(0.02)
            with connection(process) as client:
                yield client
        finally:
            if process.poll() is None:
                process.kill()
