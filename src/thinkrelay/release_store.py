"""Private Linux release store. The only mutable selection is one JSON document."""

from contextlib import contextmanager
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

from .wheel_package import inspect_wheel


LIMIT = 8 * 1024 * 1024
HEX = r"[0-9a-f]{64}"
# The v1 launcher contract covers the original offline CLI as well as lazy imports
# used by project hooks, adapters and Hub recovery. New modules are additive.
REQUIRED = frozenset("""
__init__ __main__ adapter benchmark candidate claude_adapter cli codex_adapter compact
continuity continuity_schema continuity_store control_demo core demo demo_adapter
demo_exchange demo_fixture demo_setup doctor emergency environment evaluation governance
governance_rules handoff hub hub_check hub_ledger integrated isolation ledger messages
observation parallel profiles progress project project_config project_doctor project_hooks
resume_cli resume_demo reviews route_cli route_demo routing shadow storage validation worktrees
""".split())


class Blocked(Exception):
    """Only fixed, non-sensitive reasons may cross the CLI boundary."""


def require(ok, code):
    if not ok:
        raise Blocked(code)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def directory(path):
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o700, "unsafe_directory")
    return info


def read(path, *, private=True):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as fp:
        before = os.fstat(fp.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_size <= LIMIT
                and (not private or (before.st_uid == os.geteuid() and before.st_nlink == 1
                                     and stat.S_IMODE(before.st_mode) == 0o600)), "unsafe_file")
        data = fp.read(LIMIT + 1)
        after = path.lstat()
        require(os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns
                and len(data) == before.st_size, "file_changed")
        return data


def create(path, data, mode=0o600):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode), "wb") as fp:
        fp.write(data)
        fp.flush()
        os.fsync(fp.fileno())


def sync(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def new_root(path):
    require(path.is_absolute() and path.resolve() == path and not os.path.lexists(path),
            "new_prefix_required")
    info = path.parent.stat()
    require(info.st_uid == os.geteuid() and not info.st_mode & 0o022,
            "unsafe_prefix_parent")
    for part in (path, *path.parents):
        require(part.name not in (".git", ".thinkrelay"), "prefix_inside_project")
        marker = part / ".git"
        # An empty directory (e.g. a sandbox mount) alone is not a repository.
        if os.path.lexists(marker):
            require(not marker.is_symlink() and marker.is_dir() and not any(marker.iterdir()),
                    "prefix_inside_project")


def publish(staging, path):
    # Both names are in the same user-owned directory. Never replace a racing installation.
    rename = getattr(ctypes.CDLL(None), "renameat2", None)
    require(rename is not None and rename(-100, os.fsencode(staging),
                                          -100, os.fsencode(path), 1) == 0,
            "install_publish_failed")
    sync(path.parent)


@contextmanager
def locked(root, write):
    require(root.resolve(strict=True) == root, "unsafe_prefix")
    info = directory(root)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        require(os.path.samestat(info, os.fstat(fd)), "prefix_changed")
        try:
            fcntl.flock(fd, fcntl.LOCK_NB | (fcntl.LOCK_EX if write else fcntl.LOCK_SH))
        except BlockingIOError:
            raise Blocked("installation_busy") from None
        directory(root / "bin")
        directory(root / "releases")
        yield
    finally:
        os.close(fd)


def version_key(version):
    match = re.fullmatch(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})"
                         r"(?:(\.dev|b)(0|[1-9][0-9]{0,8}))?", version)
    require(match, "unsupported_version")
    major, minor, patch, stage, serial = match.groups()
    return int(major), int(minor), int(patch), {".dev": 0, "b": 1, None: 2}[stage], int(serial or 0)


def unpack(data, expected):
    require(len(data) <= LIMIT and digest(data) == expected, "wheel_digest_mismatch")
    try:
        version, files = inspect_wheel(data)
    except ValueError:
        raise Blocked("incompatible_wheel") from None
    require(version_key("0.5.1.dev1") <= version_key(version) < version_key("2.0.0.dev0")
            and all("thinkrelay/" + name + ".py" in files for name in REQUIRED),
            "incompatible_wheel")
    return dict(version=version, sha256=expected), files


def validate_state(state):
    require(set(state) == {"schema", "generation", "installation", "active", "previous",
                           "releases", "projects"} and state["schema"] == 1
            and type(state["schema"]) is int and type(state["generation"]) is int
            and state["generation"] >= 1
            and re.fullmatch(HEX, state["installation"]), "invalid_installation")
    releases = state["releases"]
    require(state["active"] in releases and (state["previous"] is None or
            state["previous"] in releases and state["previous"] != state["active"]),
            "invalid_installation")
    for key, value in releases.items():
        require(re.fullmatch(HEX, key) and set(value) == {"version", "sha256"}
                and re.fullmatch(HEX, value["sha256"]), "invalid_installation")
        version_key(value["version"])
    for key, value in state["projects"].items():
        require(re.fullmatch(HEX, key) and set(value) == {"release", "binding"}
                and value["release"] in releases and re.fullmatch(HEX, value["binding"]),
                "invalid_installation")


def _seal(root, state):
    # Detect accidental edits and copies. The installation owner remains trusted.
    info = directory(root)
    check = digest(encode([info.st_dev, info.st_ino, state]))
    return encode(dict(state=state, checksum=check))


def load(root):
    raw = read(root / "state.json")
    state = json.loads(raw)["state"]
    require(_seal(root, state) == raw, "invalid_installation")
    validate_state(state)
    return state


def save(root, state):
    validate_state(state)
    data = _seal(root, state)
    require(len(data) <= LIMIT, "registry_full")
    tmp = root / (".pending-" + os.urandom(16).hex())
    create(tmp, data)
    os.replace(tmp, root / "state.json")
    sync(root)


def verify(root, state, key):
    """Recheck both the original wheel and every file that Python can import."""
    path = root / "releases" / key
    directory(path)
    metadata = state["releases"][key]
    info, files = unpack(read(path / "package.whl"), metadata["sha256"])
    require(info == metadata, "release_changed")
    # Only directories implied by the inspected wheel may exist. Validate
    # parents first, including the PEP 639 .dist-info/licenses directory.
    children = {path: {"package.whl"}}
    for name in files:
        parent = path
        for part in name.split("/"):
            children.setdefault(parent, set()).add(part)
            parent = parent / part
    for folder, expected in children.items():
        directory(folder)
        require(set(os.listdir(folder)) == expected, "release_changed")
    for name, content in files.items():
        require(read(path / name) == content, "release_changed")
    return path


def smoke(path):
    # Run only a digest-pinned, approved release. No project, personal settings or CLI login.
    code = """import importlib, sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
for source in (Path(sys.argv[1]) / 'thinkrelay').glob('*.py'):
    if source.stem != '__main__':
        importlib.import_module('thinkrelay.' + source.stem)
from thinkrelay import cli
if not callable(cli.main): sys.exit(2)
print("ready")"""
    with tempfile.TemporaryDirectory() as folder:
        p = subprocess.run([sys.executable, "-IBS", "-c", code, str(path)], cwd=folder,
                           env={"HOME": folder, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
    require((p.returncode, p.stdout, p.stderr) == (0, b"ready\n", b""), "release_probe_failed")


def stage(root, state, data, info, files):
    # Incomplete or failed staging directories are never selected, reused or auto-deleted.
    key = os.urandom(32).hex()
    path = root / "releases" / key
    path.mkdir(mode=0o700)
    create(path / "package.whl", data)
    folders = set()
    for name, content in files.items():
        dest = path / name
        for parent in reversed(dest.relative_to(path).parents):
            if parent != Path(".") and parent not in folders:
                (path / parent).mkdir(mode=0o700)
                folders.add(parent)
        create(dest, content)
    for folder in sorted(folders, key=lambda f: len(f.parts), reverse=True):
        sync(path / folder)
    sync(path)
    sync(path.parent)
    state["releases"][key] = info
    smoke(verify(root, state, key))
    verify(root, state, key)
    return key
