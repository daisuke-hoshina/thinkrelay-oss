"""Exercise the installed module entry point with an untrusted inventory."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class DoctorCLI(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.home = Path(self.scratch.name)
        repo = Path(__file__).resolve().parents[1]
        self.data = json.loads((repo / "examples/doctor.json").read_bytes())

    def diagnose(self, expected, raw=None, *args):
        import thinkrelay
        module_root = Path(thinkrelay.__file__).resolve().parents[1]
        sentinel = self.home / "settings.json"
        sentinel.write_bytes(b"do-not-change")
        proc = subprocess.run(
            [sys.executable, "-BPS", "-m", "thinkrelay", "doctor", *args],
            cwd=self.home, env=dict(HOME=str(self.home), PATH=os.defpath, PYTHONPATH=str(module_root)),
            input=json.dumps(self.data).encode() if raw is None else raw,
            capture_output=True, timeout=20,
        )
        self.assertEqual(proc.returncode, expected, proc.stderr)
        self.assertEqual(proc.stderr, b"")
        self.assertEqual(list(self.home.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b"do-not-change")
        self.assertNotIn(b"secret", proc.stdout)
        return json.loads(proc.stdout)

    def test_example_and_wrong_recipient(self):
        self.assertEqual(self.diagnose(0), dict(schema_version=1, status="clear", reasons=[]))
        self.data["hooks"][0]["destination"] = "beta"
        self.assertEqual(self.diagnose(2), dict(schema_version=1, status="hold",
                                                reasons=["foreign_destination"]))

    def test_full_inventory_required(self):
        self.data["inventory_complete"] = False
        self.data["projects"][1]["watch"] = "/state/alpha/secret"
        self.data["hooks"][0]["guard"] = "after"
        self.assertEqual(self.diagnose(2)["reasons"],
                         ["incomplete_inventory", "path_overlap", "unsafe_guard"])

    def test_no_recovery_from_bad_input(self):
        raw = json.dumps(self.data).encode()
        for value in (raw.replace(b'"alpha"', b'"secret"', 1),
                      b'{"target":"secret",' + raw[1:], b"\xff", b"", raw + b"{}"):
            with self.subTest(size=len(value)):
                self.assertEqual(self.diagnose(2, value)["decision"], "hold")
        self.assertEqual(self.diagnose(2, raw, "--config", "secret")["decision"], "hold")

    def test_size_limit(self):
        raw = json.dumps(self.data).encode().ljust(4 * 1024 * 1024)
        self.assertEqual(self.diagnose(0, raw)["status"], "clear")
        self.assertEqual(self.diagnose(2, raw + b" ")["decision"], "hold")
