"""Exercise the adapter's mount list with two inert files and no network or accounts."""

from pathlib import Path
import subprocess
import tempfile

from .isolation import _HOME, _job, _sandbox
from .runtime_sources import CLI


def exclusions(mode, reasons, probes):
    """A generic isolation result cannot stand in for a product's own mount check."""
    if "global_hooks" not in reasons:
        return "unverified" if "hook_config_unverified" in reasons else "none_detected"
    if (mode != "dedicated" and probes and all(p == "verified" for p in probes)
            and not reasons - {"global_hooks", "login_refresh_unverified", "login_concurrency_unverified"}):
        return "excluded_in_probe"
    return "detected"


_CHECK = """
import os, sys
from pathlib import Path
home = Path.home()
binary, login = Path(sys.argv[1]), Path(sys.argv[2])
def readonly(path):
    return bool(os.statvfs(path).f_flag & os.ST_RDONLY)
if (home == Path('/home/lab') and set(home.iterdir()) == {login.parent}
        and set(login.parent.iterdir()) == {login}
        and os.environ.get(sys.argv[3]) == str(login.parent)
        and binary.read_bytes() == b'placeholder' and login.read_bytes() == b'fixture'
        and set(binary.parent.iterdir()) == {binary}
        and readonly(binary) and readonly(login)
        and Path.cwd() == Path('/job') and not list(Path.cwd().iterdir()) and readonly('/job')
        and not Path(sys.argv[4]).exists()
        and not {'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'THINKRELAY_CLI_HOME',
                 'THINKRELAY_LOGIN_SOURCE'} & os.environ.keys()):
    print('isolated')
"""


def probe(adapter):
    name, login, variable, _ = CLI[adapter]
    try:
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            base = Path(folder)
            binary, credential = base / "placeholder", base / "fixture"
            binary.write_bytes(b"placeholder")
            credential.write_bytes(b"fixture")
            args = _sandbox(adapter, binary, credential, network=False)
            command = args + _job() + [_CHECK, "/opt/" + name, _HOME + "/" + login, variable, folder]
            result = subprocess.run(command, cwd="/", env={"PATH": "/usr/bin:/bin"},
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=10)
            return result.returncode == 0 and result.stdout == b"isolated\n"
    except (OSError, subprocess.SubprocessError):
        return False
