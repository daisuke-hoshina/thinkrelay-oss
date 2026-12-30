"""Owner-operated local stop. No Hub, message route or SQLite writer is needed."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import stat

from .storage import LEDGER_VERSION
from .validation import Hold, check_mounts, checked_path, identifier


def _require(condition):
    if not condition:
        raise Hold("unverified_stop_target", "store")


def _private(info):
    return info.st_uid == os.geteuid() and not info.st_mode & 0o077


def _check_ledger(store, directory, project_id):
    # Only the fixed identity is needed. Read the existing database without
    # joining the Hub's transaction or creating any SQLite side files.
    name = "thinkrelay.sqlite3"
    before = os.stat(name, dir_fd=directory, follow_symlinks=False)
    _require(_private(before) and stat.S_ISREG(before.st_mode) and before.st_nlink == 1)
    # The local ledger uses SQLite's rollback journal. A WAL reader can
    # require shared-memory writes, which are outside the stop operation.
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            side = os.stat(name + suffix, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        _require(suffix == "-journal" and _private(side) and stat.S_ISREG(side.st_mode)
                 and side.st_nlink == 1)
    uri = (store / name).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        _require(db.execute("PRAGMA user_version").fetchone() == (LEDGER_VERSION,))
        identities = db.execute("SELECT project, root, store FROM authority LIMIT 2").fetchall()
        _require(len(identities) == 1)
        project, root, location = identities[0]
        _require(project == project_id and location == str(store)
                 and isinstance(root, str) and Path(root) in store.parents)
    _require(os.path.samestat(before, os.stat(name, dir_fd=directory, follow_symlinks=False)))


def emergency_stop(store: Path, project_id: str) -> dict:
    """Latch the selected project's STOP marker. There is deliberately no automatic reset."""
    if not isinstance(store, Path) or not identifier(project_id):
        raise Hold("invalid_stop_target", "store")
    checked_path(str(store), "store", {})
    check_mounts([store])
    try:
        fd = os.open(store, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            _require(_private(info) and os.path.samestat(info, store.lstat()))
            _check_ledger(store, fd, project_id)
            _require(os.path.samestat(info, store.lstat()))
            try:
                os.mkdir("STOP", mode=0o700, dir_fd=fd)
                duplicate = False
            except FileExistsError:
                duplicate = True
            marker = os.stat("STOP", dir_fd=fd, follow_symlinks=False)
            _require(stat.S_ISDIR(marker.st_mode) and _private(marker))
            os.fsync(fd)
            _require(os.path.samestat(info, store.lstat()))
        finally:
            os.close(fd)
    except (OSError, sqlite3.Error, ValueError, OverflowError):
        raise Hold("stop_unconfirmed", "store") from None
    return dict(project_id=project_id, stop_requested=True, duplicate=duplicate)
