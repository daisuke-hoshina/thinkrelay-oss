"""Offline setup and read-only checks for one owner-managed Linux Git checkout."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
from uuid import uuid4

from .project_config import default_config, parse_config, valid_project_id
from .validation import Hold, check_mounts, checked_path

CONFIG = "thinkrelay.toml"
PRIVATE = ".thinkrelay"
DIRECTORIES = ("state", "inbox", "artifacts", "continuity", "audit", "sessions")
_IGNORE = b"*\n"
_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _require(condition, reason):
    if not condition:
        raise Hold(reason, "project")


def _entry(parent, name):
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _owned(info):
    return info.st_uid == os.geteuid() and not info.st_mode & 0o022


@contextmanager
def _directory(parent, name):
    fd = os.open(name, _FLAGS | os.O_DIRECTORY, dir_fd=parent)
    try:
        yield fd
        current = _entry(parent, name)
        _require(current and os.path.samestat(current, os.fstat(fd)), "project_changed")
    finally:
        os.close(fd)


def _read(parent, name, *, private=False):
    info = _entry(parent, name)
    _require(info and stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _owned(info)
             and (not private or stat.S_IMODE(info.st_mode) == 0o600), "unsafe_project_file")
    _require(info.st_size <= 65536, "oversized_project_file")
    with os.fdopen(os.open(name, _FLAGS, dir_fd=parent), "rb") as stream:
        _require(os.path.samestat(info, os.fstat(stream.fileno())), "project_changed")
        data = stream.read(65537)
        after = _entry(parent, name)
        _require(after and os.path.samestat(info, after) and info.st_ctime_ns == after.st_ctime_ns
                 and len(data) == info.st_size, "project_changed")
    return data


def _create(parent, name, data):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                 dir_fd=parent)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(fd)
    os.fsync(parent)


def _git(root, *args):
    # Do not inherit Git overrides, hooks, filesystem monitors or a user-selected executable.
    command = ["/usr/bin/git", "--no-optional-locks", "-c", "core.fsmonitor=false",
               "-c", "core.hooksPath=/dev/null", *args]
    result = subprocess.run(command, cwd=root, timeout=10, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                                 "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ALLOW_PROTOCOL": "",
                                 "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"})
    _require(result.returncode == 0, "unverified_repository")
    return result.stdout


@contextmanager
def _checkout(root, *, write=False, observe=False):
    try:
        checked_path(str(root), "project", {})
        check_mounts([root])
        with _directory(None, root) as directory:
            _require(_owned(os.fstat(directory)), "unsafe_project_root")
            if write or not observe:
                fcntl.flock(directory, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            meta = _entry(directory, ".git")
            _require(meta and stat.S_ISDIR(meta.st_mode) and _owned(meta), "git_root_required")
            with _directory(directory, ".git") as git:
                _require(_entry(git, "commondir") is None, "shared_git_directory")
                paths = _git(root, "rev-parse", "--show-toplevel", "--absolute-git-dir")
                _require(paths == os.fsencode(f"{root}\n{root}/.git\n"), "git_root_required")
                _require(not _git(root, "ls-files", "--cached", "-z", "--", PRIVATE),
                         "tracked_private_state")
                yield directory, git
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError):
        raise Hold("unverified_project", "project") from None


def _identity(info):
    return [info.st_dev, info.st_ino]


def _binding(directory, git, area, project_id):
    # The file belongs to this checkout only. Never use it as an authorization record.
    locations = {}
    for name in (".", *DIRECTORIES):
        info = _entry(area, name)
        _require(info and stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
                 and info.st_uid == os.geteuid(), "unsafe_private_directory")
        locations[name] = _identity(info)
    # The ledger and session registrations use absolute paths. Moving a whole checkout
    # can preserve every inode but invalidate those paths.
    path = os.readlink(f"/proc/self/fd/{directory}")
    marker = dict(schema_version=1, project_id=project_id,
                  location=hashlib.sha256(os.fsencode(path)).hexdigest(),
                  root=_identity(os.fstat(directory)),
                  git=_identity(os.fstat(git)), directories=locations)
    return (json.dumps(marker, sort_keys=True) + "\n").encode()


def _verify(directory, git, project_id):
    _require(_entry(directory, PRIVATE) is not None, "setup_required")
    with _directory(directory, PRIVATE) as area:
        expected = _binding(directory, git, area, project_id)
        _require(_read(area, "binding.json", private=True) == expected, "project_binding_mismatch")
        _require(_read(area, ".gitignore", private=True) == _IGNORE, "unsafe_private_ignore")
        with _directory(area, "state") as state:
            return any(_entry(state, name) for name in ("STOP", "disabled"))


def _initialize(directory, git, project_id):
    # Write the binding last. An interrupted initialization cannot be mistaken for success.
    os.mkdir(PRIVATE, mode=0o700, dir_fd=directory)
    with _directory(directory, PRIVATE) as area:
        _create(area, ".gitignore", _IGNORE)
        for name in DIRECTORIES:
            os.mkdir(name, mode=0o700, dir_fd=area)
        _create(area, "binding.json", _binding(directory, git, area, project_id))
    os.fsync(directory)


def setup(root: Path, *, project_id=None, plan=False):
    """Create only missing project configuration and an entirely new private area."""
    _require(project_id is None or valid_project_id(project_id), "invalid_project_id")
    with _checkout(root, write=not plan) as (directory, git):
        existing = _entry(directory, CONFIG) is not None
        prepared = _entry(directory, PRIVATE) is not None
        if existing:
            raw = _read(directory, CONFIG)
            configured = parse_config(raw)["project_id"]
            _require(project_id is None or configured == project_id, "project_id_mismatch")
            project_id = configured
        else:
            _require(not prepared, "unmanaged_private_state")
            if not plan:
                project_id = project_id or "project-" + uuid4().hex
                raw = default_config(project_id)
                parse_config(raw)
                _create(directory, CONFIG, raw)
        if prepared:
            _verify(directory, git, project_id)
        elif not plan:
            _initialize(directory, git, project_id)
            _verify(directory, git, project_id)
        if not plan:
            _require(raw == _read(directory, CONFIG), "project_changed")
        changes = ([] if existing else [CONFIG]) + ([] if prepared else [PRIVATE])
        return dict(schema_version=1, status="plan" if plan else "created" if changes else "ready",
                    project_id=project_id, changes=changes, launch_authorized=False)


def inspect_project(root: Path):
    """Check the on-disk identity without initializing a database or granting a session."""
    with _checkout(root) as (directory, git):
        _require(_entry(directory, CONFIG) is not None, "setup_required")
        config = parse_config(_read(directory, CONFIG))
        stopped = _verify(directory, git, config["project_id"])
        return config, stopped
