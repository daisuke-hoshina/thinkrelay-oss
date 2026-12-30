"""単一ホストの所有者専用領域で使う追記記録。用途ごとに保存先を分離する。"""

from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import time

from .validation import Hold, Refusal, check_mounts, checked_path


_VERSION = 2
_TABLES = (
    "CREATE TABLE events (id INTEGER PRIMARY KEY, body TEXT NOT NULL, digest TEXT NOT NULL)",
    "CREATE TABLE tail (size INTEGER NOT NULL, digest TEXT NOT NULL)",
)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _require(ok, reason="corrupt_store"):
    if not ok:
        raise Hold(reason, "continuity.store")


def _private(info, mode):
    return info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode


@contextmanager
def _exclusive(directory):
    # 空ディレクトリでの初期化、SQLite の回復、原本の照合を同じ順番で直列化。
    try:
        checked_path(str(directory), "continuity.store", {})
        check_mounts([directory])
    except Refusal:
        raise Hold("unsafe_store", "continuity.store") from None
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        _require(_private(info, 0o700), "unsafe_store")
        until = time.monotonic() + 5
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                _require(time.monotonic() < until, "store_busy")
                time.sleep(0.01)
        _require(os.path.samestat(info, directory.lstat()), "unsafe_store")
        yield info
    finally:
        os.close(fd)


def _files(directory, create, filename):
    path = directory / filename
    entries = set(os.listdir(directory))
    if not entries and create:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        return path, True
    _require(filename in entries and entries <= {filename, filename + "-journal"}, "unsafe_store")
    for name in entries:
        info = (directory / name).lstat()
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _private(info, 0o600),
                 "unsafe_store")
    return path, False


class _Journal:
    def __init__(self, db, seed, new):
        self.db = db
        self.events = []
        self.tail = seed
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN IMMEDIATE")
        if new:
            for sql in _TABLES:
                db.execute(sql)
            db.execute(f"PRAGMA user_version={_VERSION}")
            db.execute("INSERT INTO tail VALUES (0, ?)", (seed,))
            return
        _require(db.execute("PRAGMA user_version").fetchone() == (_VERSION,), "unsupported_store")
        _require(tuple(sql for sql, in db.execute("SELECT sql FROM sqlite_schema ORDER BY name")) == _TABLES)
        _require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)])
        # トランザクションの途中から復旧したときにも通知予約を失わない。
        # ハッシュは欠損・破損・保存先の取り違えを検出するためのもので、認証には使わない。
        for index, body, checksum in db.execute("SELECT id,body,digest FROM events ORDER BY id"):
            _require(index == len(self.events) + 1 and checksum == digest([self.tail, body]))
            self.events.append(json.loads(body))
            self.tail = checksum
        _require(db.execute("SELECT * FROM tail").fetchall() == [(len(self.events), self.tail)])

    def append(self, event):
        body = json.dumps(event, sort_keys=True, separators=(",", ":"))
        self.tail = digest([self.tail, body])
        self.events.append(event)
        self.db.execute("INSERT INTO events VALUES (?, ?, ?)", (len(self.events), body, self.tail))
        self.db.execute("UPDATE tail SET size=?, digest=?", (len(self.events), self.tail))

    def begin_save(self, event):
        # より新しい境界で保存が中断した場合にも、前の境界へは戻らない。
        self.append(event)
        self.db.commit()
        self.db.execute("BEGIN IMMEDIATE")


@contextmanager
def journal(store, *, create=False, purpose="continuity"):
    """通知を返す前に生成権の取得を確定。アクセス不能時には再作成しない。"""
    _require(isinstance(store, Path) and store.is_absolute()
             and purpose in ("continuity", "mailbox"), "unsafe_store")
    try:
        with _exclusive(store) as info:
            path, new = _files(store, create, purpose + ".sqlite3")
            file = path.lstat()
            seed = digest([f"{purpose}-v{_VERSION}", str(store), info.st_dev, info.st_ino,
                           file.st_dev, file.st_ino])
            with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True,
                                         isolation_level=None, timeout=1)) as db, db:
                yield _Journal(db, seed, new)
    except (sqlite3.Error, ValueError, TypeError, RecursionError, OverflowError):
        raise Hold("corrupt_store", "continuity.store") from None
    except OSError:
        raise Hold("store_unavailable", "continuity.store") from None
