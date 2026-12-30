"""Execute the two proposed Python files in a disposable offline namespace."""

from pathlib import Path
import subprocess
import tempfile

from .adapter import digest, encode, require
from .validation import Hold
from .project_doctor import _probe_isolation as available

_PROGRAM = """
import os, sys, unittest, resource
for limit, amount in ((resource.RLIMIT_CPU, 6), (resource.RLIMIT_AS, 256*1024*1024),
                      (resource.RLIMIT_FSIZE, 0), (resource.RLIMIT_CORE, 0),
                      (resource.RLIMIT_NPROC, 0), (resource.RLIMIT_NOFILE, 32)):
    resource.setrlimit(limit, (amount, amount))
sys.path.insert(0, '/job')
suite = unittest.defaultTestLoader.loadTestsFromName(sys.argv[1])
with open(os.devnull, 'w') as log:
    result = unittest.TextTestRunner(stream=log).run(suite)
sys.exit(0 if result.testsRun and result.wasSuccessful() and not result.skipped else 13)
"""


def test_files(files, test):
    """Only statuses leave the namespace. A passing worker test is not proof of safety."""
    require(test in files and len(files) == 2, "invalid_test")
    with tempfile.TemporaryDirectory() as folder:
        for name, value in files.items():
            require(Path(name).name == name and name.endswith(".py"), "invalid_test")
            (Path(folder) / name).write_bytes(value.encode())
        args = ["/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
                "--new-session", "--die-with-parent", "--cap-drop", "ALL", "--clearenv",
                "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8",
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                "--dev", "/dev", "--proc", "/proc", "--ro-bind", folder, "/job",
                "--chdir", "/job", "--", "/usr/bin/python3", "-IBS", "-c", _PROGRAM, test[:-3]]
        try:
            result = subprocess.run(args, cwd="/", env={}, timeout=12, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (subprocess.SubprocessError, OSError):
            raise Hold("test_unavailable", "hub") from None
        require(result.returncode in (0, 13), "test_unavailable")
    return dict(passed=result.returncode == 0, files=digest(encode(files)),
                protocol=digest(_PROGRAM.encode()))
