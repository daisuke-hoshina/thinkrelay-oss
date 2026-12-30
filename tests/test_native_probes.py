"""Only synthetic files, process records and in-memory WebSocket frames."""

import base64
from contextlib import nullcontext
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from thinkrelay import cli, native_peer as peer, native_rotation as rotation, native_runtime as runtime
from thinkrelay.validation import Hold


class Probes(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_mode_is_explicit_and_cannot_mix_with_other_checks(self):
        for command, flag, mode in (("native", "--check-rotation", "rotation"),
                                    ("connect", "--check-existing", "existing")):
            args = [command, "probe", "--adapter", "codex", flag]
            self.assertEqual(cli._arguments(args)[1]["mode"], mode)
            with self.assertRaisesRegex(Hold, "duplicate_argument"):
                cli._arguments(args + [flag])
            extra = "--check-separation" if command == "native" else "--check-delivery"
            with self.assertRaisesRegex(Hold, "duplicate_argument"):
                cli._arguments(args + [extra])

    def test_rotation_only_uses_synthetic_source(self):
        with self.assertRaisesRegex(Hold, "native_fixture_unverified"):
            runtime._command("codex", 77, mode="rotation")
        args = runtime._command("codex", 77, mode="rotation", fixture_fd=78)
        pos = args.index("/proc/self/fd/78")
        self.assertEqual((args[pos-1], args[pos+1]), ("--ro-bind", "/home/lab/.codex/auth.json"))
        self.assertNotIn("--share-net", args)
        self.assertIn("--unshare-all", args)
        path = self.root / "fixture"
        path.write_bytes(b"{}")
        with path.open("rb") as stream:
            before = rotation._generation(path.stat())
            rotation._verify_source(path, stream, before)
            path.write_bytes(b"{ }")
            with self.assertRaisesRegex(Hold, "native_fixture_changed"):
                rotation._verify_source(path, stream, before)
            old = rotation._generation(path.stat())
            path.rename(self.root / "old")
            path.write_bytes(b"{ }")
            with self.assertRaisesRegex(Hold, "native_fixture_changed"):
                rotation._verify_source(path, stream, old)

    def test_rotation_does_not_advance_past_one_missing_reader(self):
        children = [Mock(stdout=io.BytesIO(data)) for data in (b"0", b"")]
        with patch.object(rotation.select, "select", return_value=([1], [], [])):
            with self.assertRaisesRegex(Hold, "native_probe_unverified"):
                rotation._barrier(children, None, time.monotonic()+2)
        for child in children:
            child.stdin.write.assert_not_called()
        with self.assertRaisesRegex(Hold, "native_probe_unverified"):
            rotation._barrier(children, None, time.monotonic()-1)

    def test_claude_record_must_bind_process_namespace_version_session_and_project(self):
        record = dict(pid=17, sessionId="expected", cwd="/job", version="2.1.358",
                      procStart=125, pidDomain="linux::pid:[1]")
        evidence = ("expected", 17, "125", "linux::pid:[1]")
        peer._match_record(record, *evidence)
        for field, value in dict(pid=18, cwd="/elsewhere", sessionId="other", procStart=126,
                                 version="other", pidDomain="linux::pid:[2]").items():
            with self.subTest(field=field), self.assertRaisesRegex(Hold, "native_unverified_peer"):
                peer._match_record(dict(record, **{field: value}), *evidence)

    def test_claude_recognizes_only_the_verified_pid_record(self):
        process = Mock(pid=34)
        with patch.object(runtime, "_peer"), patch.object(runtime, "_delivery") as deliver, \
                patch("thinkrelay.claude_adapter._client", return_value=nullcontext(process)), \
                patch("thinkrelay.claude_adapter._send"), patch("uuid.uuid4", return_value="expected"), \
                patch("thinkrelay.claude_adapter._events", return_value=[
                    dict(type="system", subtype="ui_invalidate", session_id="expected"),
                    dict(type="control_response", response=dict(subtype="success", request_id="probe",
                         response=dict(pid=34, claude_code_version="2.1.358")))]), \
                patch.object(peer, "session_record", side_effect=Hold("mismatch", "test")) as verify:
            with self.assertRaisesRegex(Hold, "mismatch"):
                runtime._claude(observe=True, existing=True)
            verify.assert_called_once_with(process, "expected")
            deliver.assert_not_called()

    def test_socket_link_rejects_unexpected_names_directories_and_permissions(self):
        link = self.root / "probe.sock"
        directory = self.root / f"codex-daemon-{os.geteuid()}"
        directory.mkdir(mode=0o700)
        self.enterContext(patch.object(peer, "_SOCKET", link))
        for target in (self.root / "outside", directory / "wrong", directory / ("f"*64)):
            target.touch(mode=0o600)
            link.symlink_to(target)
            with self.assertRaisesRegex(Hold, "native_unverified_peer"):
                peer._endpoint()
            link.unlink()
        link.symlink_to(directory / ("a"*64))
        directory.chmod(0o770)
        with self.assertRaisesRegex(Hold, "native_unverified_peer"):
            peer._endpoint()

    def test_socket_uid_and_pid_verified_before_handshake(self):
        for pid, uid in ((31, os.geteuid()), (30, os.geteuid()+1)):
            with patch.object(peer, "_peer"), patch.object(peer, "_endpoint", return_value=("fixture", ())), \
                    patch.object(peer.socket, "socket") as setup:
                channel = setup.return_value.__enter__.return_value
                channel.getsockopt.return_value = struct.pack("3i", pid, uid, 0)
                with self.assertRaisesRegex(Hold, "native_unverified_peer"), peer.connection(Mock(pid=30)):
                    self.fail()
                channel.sendall.assert_not_called()

    def test_existing_codex_requires_same_loaded_thread_without_pagination(self):
        thread = dict(id="known", cwd="/job", ephemeral=True, turns=[])
        start = dict(thread=thread, approvalPolicy="never", sandbox=dict(type="readOnly"),
                     modelProvider="openai", instructionSources=[])
        values = [dict(data=[]), dict(data=["wrong"]), dict(data=["known", "other"]),
                  dict(data=["known"], nextCursor="more"), dict(data=["known"], nextCursor=None)]
        for index, loaded in enumerate(values):
            home = self.root / str(index)
            home.mkdir()
            first, second = Mock(thread=None), Mock(thread=None)
            first.call.side_effect = [{}, {}, {}, start, dict(thread=thread)]
            second.call.side_effect = [{}, loaded, dict(thread=dict(thread, cwd="/other"))]
            with patch.object(runtime, "_HOME", home), patch.object(runtime, "_peer"), \
                    patch.object(runtime, "_before_thread"), patch.object(peer, "listener",
                    return_value=nullcontext(first)), patch.object(peer, "connection",
                    return_value=nullcontext(second)), self.assertRaisesRegex(Hold, "native_unverified_peer"):
                runtime._codex(observe=True, existing=True)
            self.assertEqual(second.call.call_count, 3 if index == 4 else 2)
            self.assertNotIn("thread/start", [c.args[0] for c in second.call.call_args_list])

    def websocket(self, frames=b"", *, valid=True):
        key = b"fixture-key-test"
        challenge = base64.b64encode(key) + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        reply = base64.b64encode(hashlib.sha1(challenge, usedforsecurity=False).digest()) if valid else b"x"
        data = (b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                b"Sec-WebSocket-Accept: " + reply + b"\r\n\r\n" + frames)
        channel = Mock()
        channel.recv.side_effect = io.BytesIO(data).read
        with patch.object(peer.os, "urandom", return_value=key):
            return peer._SocketClient(Mock(), channel)

    def test_connection_is_bounded_and_rejects_a_turn(self):
        payload = json.dumps(dict(id=1, result={})).encode()
        ws = self.websocket(b"\x89\x00\x81" + bytes([len(payload)]) + payload)
        self.assertEqual(ws.call("thread/loaded/list"), {})
        before = ws.channel.sendall.call_count
        with self.assertRaisesRegex(Hold, "native_unverified_peer"):
            ws.call("turn/start")
        self.assertEqual(before, ws.channel.sendall.call_count)

    def test_rejects_wrong_upgrade_and_malformed_or_oversized_frames(self):
        with self.assertRaisesRegex(Hold, "native_unverified_peer"):
            self.websocket(valid=False)
        for frame in (b"", b"\x01\x02{}", b"\x81\x82{}", b"\x81\x03{}",
                      b"\x81\x7e\0\x02{}", b"\x81\x7f" + (2**23).to_bytes(8, "big")):
            with self.subTest(frame=frame), self.assertRaisesRegex(Hold, "native_unverified_peer"):
                self.websocket(frame).read()
