"""Linux characterization of the *storage* boundary. No real CLI or credentials."""

import fcntl
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from thinkrelay import isolation
from thinkrelay.runtime_sources import file_generation


_PROBE = r"""
import errno, fcntl, os, socket, sys
from pathlib import Path

mode, outside, netns = sys.argv[1:]
home = Path('/home/lab')
folder = home / '.claude'
login = folder / '.credentials.json'
assert Path.home() == home and Path.cwd() == Path('/job')
assert os.stat('/proc/self/ns/net').st_ino != int(netns)
assert [n for _, n in socket.if_nameindex()] == ['lo']
assert not Path(outside).exists() and not list(Path.cwd().iterdir())
assert set(home.iterdir()) == {folder}
if mode == 'masked':
    backups = folder / 'backups'
    assert set(folder.iterdir()) == {login, backups} and not list(backups.iterdir())
    assert os.stat(backups).st_dev != os.stat(folder).st_dev
    (backups / 'scratch').write_bytes(b'disposable')
    (home / '.claude.json').write_bytes(b'disposable')
    (Path('/tmp') / 'scratch').mkdir()
else:
    assert set(folder.iterdir()) == {login}
assert Path('/opt/claude').read_bytes() == b'inert'
assert not any(k.startswith(('ANTHROPIC_', 'OPENAI_', 'CODEX_')) for k in os.environ)
assert os.statvfs('/job').f_flag & os.ST_RDONLY
assert bool(os.statvfs(login).f_flag & os.ST_RDONLY) == (mode == 'worker')

if mode in ('busy', 'prepare', 'masked'):
    lock = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        assert mode == 'busy'
    else:
        assert mode in ('prepare', 'masked')
if mode == 'worker':
    assert login.read_bytes() == b'changed'
else:
    assert login.read_bytes() == b'initial'

if mode in ('worker', 'file', 'prepare', 'masked'):
    try:
        login.write_bytes(b'updated')
    except OSError as exc:
        assert mode == 'worker' and exc.errno == errno.EROFS
    else:
        assert mode != 'worker' and login.read_bytes() == b'updated'
    temp = folder / 'pending'
    temp.write_bytes(b'changed')
    temp.chmod(0o600)
    try:
        temp.replace(login)
    except OSError as exc:
        assert mode in ('worker', 'file') and exc.errno == errno.EBUSY
    else:
        assert mode in ('prepare', 'masked') and login.read_bytes() == b'changed'
print('checked')
"""


@unittest.skipUnless(os.environ.get("THINKRELAY_TEST_BWRAP") == "1", "offline Linux storage probe")
class ClaudeLoginBoundary(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        self.binary = self.root / "placeholder"
        self.binary.write_bytes(b"inert")
        self.folder = self.root / "isolated"
        self.folder.mkdir()
        self.login = self.folder / ".credentials.json"
        self.login.write_bytes(b"initial")

    def probe(self, mode):
        args = isolation._sandbox("claude-code", self.binary, self.login, network=False)
        self.assertNotIn("--share-net", args)
        i = args.index(str(self.login))
        self.assertEqual(args[i - 1:i + 2],
                         ["--ro-bind", str(self.login), "/home/lab/.claude/.credentials.json"])
        # Only this temporary fixture can be mounted for writing.
        if mode == "file":
            args[i - 1] = "--bind"
        elif mode in ("prepare", "busy", "masked"):
            args[i - 1:i + 2] = ["--bind", str(self.folder), "/home/lab/.claude"]
            if mode == "masked":
                args.extend(["--tmpfs", "/home/lab/.claude/backups"])
        else:
            self.assertEqual(mode, "worker")
        child = subprocess.run(args + isolation._job() + [
            _PROBE, mode, str(self.root), str(os.stat("/proc/self/ns/net").st_ino)],
            env={}, cwd="/", stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(child.stdout, b"checked\n")

    def test_single_writable_file_cannot_be_replaced(self):
        initial = self.login.stat()
        self.probe("file")
        self.assertEqual(self.login.read_bytes(), b"updated")
        self.assertTrue(os.path.samestat(initial, self.login.stat()))

    def test_prepare_then_new_read_only_worker(self):
        initial = self.login.stat()
        self.probe("prepare")
        self.assertFalse(os.path.samestat(initial, self.login.stat()))
        self.assertEqual(self.login.read_bytes(), b"changed")
        generation = file_generation(self.login.stat())
        self.probe("worker")
        self.assertEqual(file_generation(self.login.stat()), generation)
        self.assertEqual(self.login.read_bytes(), b"changed")
        self.assertEqual(set(self.folder.iterdir()), {self.login})

    def test_competing_manager_honors_directory_lease(self):
        fd = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.probe("busy")
        finally:
            os.close(fd)
        self.assertEqual(self.login.read_bytes(), b"initial")
        self.probe("prepare")

    def test_keep_metadata_and_backups_out_of_the_persistent_store(self):
        backups = self.folder / "backups"
        backups.mkdir()
        marker = backups / "existing"
        marker.write_bytes(b"outside")
        metadata = self.root / ".claude.json"
        metadata.write_bytes(b"outside")
        before = [file_generation(p.stat()) for p in (backups, marker, metadata)]
        self.probe("masked")
        self.assertEqual([file_generation(p.stat()) for p in (backups, marker, metadata)], before)
        self.assertEqual(set(backups.iterdir()), {marker})
        self.assertEqual(set(self.folder.iterdir()), {self.login, backups})
        self.assertEqual(self.login.read_bytes(), b"changed")
        self.probe("worker")
