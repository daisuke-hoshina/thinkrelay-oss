"""Materialize declared outputs only and pin a local, single-parent Git candidate.

The owner controls the source checkout and Git metadata. This module never runs
the submitted files and grants no permission to merge, push, or delete anything.
"""

import os
from pathlib import Path
import re
import stat
import subprocess

from .project import PRIVATE, inspect_project
from .validation import Hold, checked_path

_RESERVED = {
    "agents.md", "claude.md", "thinkrelay.toml", "hooks", "hooks.json",
    "settings.json", "settings.local.json", "config.toml", "config.json",
    "credentials", "auth.json", "authorized_keys", "id_rsa", "id_ed25519",
    "password", "passwords", "secrets", "secret", "private_key", "token", "tokens",
    "id_ecdsa", "id_dsa", "api_key", "credential", "settings", "auth",
    "config", "configuration", "oauth", "mcp", "passwd", "apikey", "access_token",
}
_KEY_FILES = (".pem", ".key", ".pfx", ".p12", ".jks", ".kdbx", ".env")
_COMPONENT = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,126}")


def _check(ok, reason="unverified_candidate"):
    if not ok:
        raise Hold(reason, "candidate")


def validate_paths(paths: list[str]) -> None:
    """Check the entire assignment together, including aliases and nested targets."""
    _check(type(paths) is list and 1 <= len(paths) <= 64, "invalid_submission")
    prefixes, leaves = {}, set()
    for name in paths:
        _check(type(name) is str and 1 <= len(name) <= 1024, "unsafe_output_path")
        components = name.split("/")
        _check(len(components) <= 32, "unsafe_output_path")
        for index, component in enumerate(components, 1):
            lower = component.lower()
            _check(_COMPONENT.fullmatch(component) and not lower.endswith(".")
                   and lower not in _RESERVED and not lower.endswith(_KEY_FILES)
                   and lower.split(".")[0] not in _RESERVED, "unsafe_output_path")
            prefix = "/".join(components[:index])
            _check(prefixes.setdefault(prefix.lower(), prefix) == prefix
                   and prefix not in leaves, "overlapping_outputs")
        leaves.add(name)
    _check(not any(str(parent) in leaves for name in leaves for parent in Path(name).parents),
           "overlapping_outputs")


def _contents(files):
    _check(type(files) is dict, "invalid_submission")
    validate_paths(list(files))
    contents = {}
    for key, value in files.items():
        _check(type(value) is str and len(value) <= 65536 and "\x00" not in value,
               "invalid_submission")
        contents[key] = value.encode("utf-8")
        _check(len(contents[key]) <= 65536, "invalid_submission")
    return contents


def _oid(value):
    _check(type(value) is str and re.fullmatch(r"[a-f0-9]{40}", value), "invalid_revision")
    return value


def _git(directory, *args, data=b"", index=None):
    env = dict(PATH="/usr/bin:/bin", LANG="C", GIT_CONFIG_GLOBAL="/dev/null",
               GIT_CONFIG_NOSYSTEM="1", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1",
               GIT_ATTR_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="",
               GIT_CEILING_DIRECTORIES=str(directory.parent),
               GIT_AUTHOR_NAME="ThinkRelay", GIT_AUTHOR_EMAIL="candidate@thinkrelay.invalid",
               GIT_COMMITTER_NAME="ThinkRelay", GIT_COMMITTER_EMAIL="candidate@thinkrelay.invalid")
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    cmd = ["/usr/bin/git", "--no-optional-locks", "-c", "core.hooksPath=/dev/null",
           "-c", "core.fsmonitor=false", "-c", "core.commitGraph=false",
           "-c", "submodule.recurse=false", "-c", "commit.gpgSign=false"]
    proc = subprocess.run(cmd + list(args), input=data, capture_output=True, env=env,
                          cwd=directory, umask=0o077, timeout=30)
    _check(proc.returncode == 0, "candidate_git_failed")
    return proc.stdout


def _id(directory, *args, **options):
    return _oid(_git(directory, *args, **options).decode().strip())


def _area(root, area):
    _check(isinstance(area, Path) and area.is_absolute() and ".." not in area.parts)
    private = root / PRIVATE / "artifacts"
    _check(area.parent.is_relative_to(private) and area.name not in ("", ".", ".."),
           "invalid_candidate_area")
    checked_path(str(area.parent), "candidate", {})
    current = private
    for part in area.relative_to(private).parts:
        info = current.lstat()
        _check(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700,
               "invalid_candidate_area")
        current /= part


def _fresh(path, data):
    with path.open("xb") as dest:
        os.fchmod(dest.fileno(), 0o600)
        dest.write(data)
        dest.flush()
        os.fsync(dest.fileno())


def _copy_snapshot(root, repo, base, contents):
    """Copy one committed tree as a shallow repository. No working files or attributes."""
    tree = _id(root, "rev-parse", "--verify", base + "^{tree}")
    objects = {base, tree}
    destinations = {}
    for name in contents:
        destinations.update((str(parent).lower(), (str(parent), b"040000"))
                            for parent in Path(name).parents)
        destinations[name.lower()] = (name, b"100644")
    rows = _git(root, "ls-tree", "-r", "-t", "-z", "--full-tree", base)
    for row in rows.split(b"\0")[:-1]:
        metadata, raw = row.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        name = os.fsdecode(raw)
        if name.lower() in destinations:
            _check(destinations[name.lower()] == (name, mode), "unsupported_output_target")
        if kind != b"commit":  # a submodule's own objects are not part of the superproject
            objects.add(_oid(oid.decode()))
    _git(repo, "init", "--bare", "--template=", "--initial-branch=base", "-q")
    _git(root, "pack-objects", "--quiet", "--threads=1", "--window=0",
         "--no-reuse-delta", str(repo / "objects/pack/pack"),
         data="".join(f"{oid}\n" for oid in sorted(objects)).encode())
    _fresh(repo / "shallow", (base + "\n").encode())
    _git(repo, "update-ref", "refs/heads/base", base, "0" * 40)


def _commit(area, base, mode, contents):
    repo, work, index = area / "repo.git", area / "submitted", area / "candidate.index"
    if mode == "worktree":
        _git(repo, "worktree", "add", "--detach", "--no-checkout", "--lock",
             "--reason", "ThinkRelay submission", str(work), base)
    else:
        work.mkdir(mode=0o700)
    _git(repo, "read-tree", base, index=index)
    created = {work}
    for name, data in contents.items():
        output = work / name
        parent = work
        for part in Path(name).parts[:-1]:
            parent /= part
            if parent not in created:
                parent.mkdir(mode=0o700)
                created.add(parent)
        _fresh(output, data)
        oid = _id(repo, "hash-object", "-w", "--stdin", data=output.read_bytes())
        _git(repo, "update-index", "--add", "--cacheinfo", "100644", oid, name, index=index)
    tree = _id(repo, "write-tree", index=index)
    _check(tree != _id(repo, "rev-parse", base + "^{tree}"), "unchanged_submission")
    target = _id(repo, "commit-tree", tree, "-p", base, "-m", "ThinkRelay local candidate")
    _git(repo, "update-ref", "refs/heads/candidate", target, "0" * 40)
    return target


def _match(directory, name, expected):
    path = directory / name
    info = path.lstat()
    _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == len(expected)
           and info.st_uid == os.geteuid() and not info.st_mode & 0o022
           and path.read_bytes() == expected, "submission_mismatch")


def _inventory(area, contents):
    repo, work = area / "repo.git", area / "submitted"
    # Never run Git in a replaced directory or follow a symlink out of this snapshot.
    def fail(error):
        raise error

    submitted = set()
    for directory, _, files in area.walk(on_error=fail):
        info = directory.lstat()
        _check(info.st_uid == os.geteuid() and not info.st_mode & 0o022)
        if directory == area:
            _check(stat.S_IMODE(info.st_mode) == 0o700, "invalid_candidate_area")
        for name in files:
            path = directory / name
            info = path.lstat()
            _check(info.st_uid == os.geteuid() and stat.S_ISREG(info.st_mode)
                   and info.st_nlink == 1 and not info.st_mode & 0o022)
            if path.is_relative_to(work):
                submitted.add(str(path.relative_to(work)))
            elif path.is_relative_to(repo):
                _check(name not in ("alternates", "grafts", "config.worktree"))
    _check(repo.is_dir() and work.is_dir() and (repo / "config").is_file()
           and (repo / "HEAD").is_file() and (repo / "objects").is_dir())
    names = _git(repo, "config", "--file", str(repo / "config"), "--no-includes",
                 "--name-only", "--list").splitlines()
    _check(set(names) <= {b"core.repositoryformatversion", b"core.filemode", b"core.bare",
                          b"core.ignorecase", b"core.precomposeunicode"})
    _check((".git" in submitted) == (repo / "worktrees").is_dir(), "submission_mismatch")
    if ".git" in submitted:
        submitted.remove(".git")
        admin = repo / "worktrees/submitted"
        _match(work, ".git", os.fsencode(f"gitdir: {admin}\n"))
        _match(admin, "gitdir", os.fsencode(f"{work}/.git\n"))
        _match(admin, "commondir", b"../..\n")
        _match(admin, "locked", b"ThinkRelay submission\n")
    _check(submitted == set(contents), "submission_mismatch")
    for name, data in contents.items():
        _match(work, name, data)


def _inspect(area, base, target, contents):
    _check(_oid(base) != _oid(target))
    checked_path(str(area), "candidate", {})
    repo = area / "repo.git"
    _inventory(area, contents)
    _match(repo, "shallow", f"{base}\n".encode())
    _match(repo, "HEAD", b"ref: refs/heads/base\n")
    if (repo / "worktrees").is_dir():
        _match(repo, "worktrees/submitted/HEAD", f"{base}\n".encode())
    _check(_id(repo, "rev-parse", "refs/heads/candidate") == target
           and _id(repo, "rev-parse", "refs/heads/base") == base
           and _git(repo, "rev-list", "--parents", "-n1", target) == f"{target} {base}\n".encode())
    changed = _git(repo, "diff-tree", "--no-commit-id", "-r", "--no-renames", "-z",
                   "--name-only", "--no-ext-diff", "--no-textconv", base, target)
    _check(changed and set(changed.decode().split("\0")[:-1]) <= set(contents), "unexpected_changes")
    for name, data in contents.items():
        entry = _git(repo, "ls-tree", "--full-tree", "-z", target, "--", name)
        _check(entry.startswith(b"100644 blob ") and entry.endswith(b"\t" + name.encode() + b"\0"))
        _check(_git(repo, "cat-file", "blob", f"{target}:{name}") == data, "submission_mismatch")


def inspect_candidate(area: Path, *, base: str, target: str, files: dict[str, str]) -> None:
    """Recheck a specific candidate before using independently stored evidence."""
    try:
        _check(isinstance(area, Path) and area.is_absolute())
        roots = [p.parent.parent for p in area.parents if p.name == "artifacts" and p.parent.name == PRIVATE]
        _check(len(roots) == 1, "invalid_candidate_area")
        root = roots[0]
        inspect_project(root)
        _area(root, area)
        _inspect(area, base, target, _contents(files))
    except (OSError, ValueError, subprocess.SubprocessError, OverflowError):
        raise Hold("unverified_candidate", "candidate") from None


def integrate(root: Path, area: Path, *, base: str, mode: str, files: dict[str, str]) -> str:
    """Pin one local tree without staging, checking out, or updating the owner repository."""
    try:
        _check(isinstance(root, Path) and mode in ("files", "worktree"), "invalid_submission")
        contents = _contents(files)
        _, stopped = inspect_project(root)
        _check(not stopped, "project_stopped")
        _area(root, area)
        _check(_id(root, "rev-parse", "--verify", "HEAD") == _oid(base), "base_changed")
        area.mkdir(mode=0o700)
        repo = area / "repo.git"
        repo.mkdir(mode=0o700)
        _copy_snapshot(root, repo, base, contents)
        target = _commit(area, base, mode, contents)
        _inspect(area, base, target, contents)
        _check(_id(root, "rev-parse", "--verify", "HEAD") == base, "base_changed")
        _check(not inspect_project(root)[1], "project_stopped")
        return target
    except (OSError, ValueError, subprocess.SubprocessError, OverflowError):
        raise Hold("unverified_candidate", "candidate") from None
