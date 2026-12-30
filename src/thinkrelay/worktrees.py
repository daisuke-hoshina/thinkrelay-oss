"""現 Hub による作成時登録と、ローカル linked worktree の保全状況の照合。

信頼した Git 管理領域と、照合中に変更されない作業場所が前提。
整理の実行、許可の発行、作業プロセスの起動・停止は行わない。
"""

from collections import Counter
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess

from . import storage
from .messages import encode, task_for
from .storage import active, one
from .validation import Deny, Hold, Refusal, checked_path, identifier, overlap


class _Unavailable(Exception):
    """不完全な Git の観測を正常な空結果と区別する。"""


def _require(ok):
    if not ok:
        raise _Unavailable


def _git(repo, *args, ancestry=False):
    # 個人の Git 環境、設定、トレース先を継承しない。外部の clean フィルタを
    # 起動し得る status や diff を避け、読み取り用の plumbing に限定する。
    env = dict(PATH=os.defpath, LC_ALL="C", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0",
               GIT_ATTR_NOSYSTEM="1", GIT_CEILING_DIRECTORIES=str(repo.parent),
               GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1",
               GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
    command = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
               "-c", "core.commitGraph=false", "-c", "core.untrackedCache=false",
               "-c", "core.splitIndex=false", "-c", "submodule.recurse=false", *args]
    try:
        proc = subprocess.run(command, env=env, cwd=repo, timeout=10, stdin=subprocess.DEVNULL,
                              capture_output=True)
    except (OSError, subprocess.SubprocessError):
        raise _Unavailable from None
    _require(not proc.stderr)
    if ancestry:
        _require(proc.returncode in (0, 1) and not proc.stdout)
        return proc.returncode == 0
    _require(proc.returncode == 0)
    return proc.stdout


def _records(data):
    if data:
        _require(data.endswith(b"\0"))
        return data[:-1].split(b"\0")
    return []


def _file(path):
    st = path.lstat()
    _require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
    return st


def _line(path):
    _file(path)
    data = path.read_bytes()
    _require(data.endswith(b"\n") and data.count(b"\n") == 1)
    return data[:-1].decode()


def _sha(raw):
    _require(re.fullmatch(rb"[0-9a-f]{40}\n", raw))
    return raw[:-1].decode()


def _tip(tree, ref):
    # 別名で作業ブランチ自身を指す統合先や、コミット以外を指す参照は採用しない。
    fmt = "--format=%(refname)%00%(symref)%00%(objecttype)%00%(objectname)"
    name, symbolic, kind, oid = _git(tree, "for-each-ref", fmt, ref).split(b"\0")
    _require(name == os.fsencode(ref) and not symbolic and kind == b"commit")
    return _sha(oid)


def _area(project, name):
    root = Path(project["root"])
    path = checked_path(name, "worktree.path", {}, root=root)
    if (str(path.relative_to(root)) != name or path == root
            or any(overlap(path, Path(project[key])) for key in ("store", "inbox"))):
        raise Deny("unsafe_worktree", "worktree.path")
    return path


def _raise(error):
    raise error


def _management(repo):
    """通常のローカル SHA-1 リポジトリに限定。部分 clone、共有オブジェクト等は保留。"""
    git = repo / ".git"
    _require(stat.S_ISDIR(git.lstat().st_mode))
    _require(not (git / "commondir").exists())
    locks = set()
    for directory, dirs, files in git.walk(on_error=_raise):
        for name in dirs:
            _require(stat.S_ISDIR((directory / name).lstat().st_mode))
        for name in files:
            entry = directory / name
            _require(stat.S_ISREG(entry.lstat().st_mode))
            if name.endswith(".lock"):
                parts = entry.relative_to(git).parts
                locks.add(parts[1] if parts[0] == "worktrees" and len(parts) > 2 else "*")
            _require(not name.startswith("sharedindex.") and not name.endswith(".promisor"))
            _require(name not in ("config.worktree", "shallow", "alternates", "grafts"))
    _file(git / "config")
    settings = _git(repo, "config", "--file", str(git / "config"), "--no-includes", "--null", "--list")
    config = {}
    for item in _records(settings):
        key, _, value = item.partition(b"\n")
        _require(not key.startswith((b"include.", b"includeif.", b"extensions."))
                 and (not key.startswith(b"remote.") or key in (b"remote.origin.url", b"remote.origin.fetch"))
                 and key not in (b"core.worktree", b"core.sparsecheckout", b"core.sharedrepository"))
        config[key] = value
    _require(config.get(b"core.repositoryformatversion") == b"0" and config.get(b"core.bare") == b"false")
    _require(_git(repo, "rev-parse", "--absolute-git-dir") == os.fsencode(git) + b"\n")
    return locks


def _inventory(project, repository):
    repo = _area(project, repository)
    locks = _management(repo)
    root = Path(project["root"])
    folder = repo / ".git/worktrees"
    result = {}
    branches = Counter([_line(repo / ".git/HEAD").removeprefix("ref: ")])
    try:
        entries = list(folder.iterdir())
    except FileNotFoundError:
        entries = []
    for admin in entries:
        _require(stat.S_ISDIR(admin.lstat().st_mode))
        address = _line(admin / "gitdir")
        _require(address.endswith("/.git") and address.startswith(str(root) + "/"))
        path = address[len(str(root)) + 1:-5]
        tree = _area(project, path)
        _require(not overlap(tree, repo) and not any(overlap(tree, root / key) for key in result))
        _require(_line(tree / ".git") == f"gitdir: {admin}" and _line(admin / "commondir") == "../..")
        _require(_git(tree, "rev-parse", "--absolute-git-dir") == os.fsencode(admin) + b"\n")
        head = _line(admin / "HEAD")
        branch = head.removeprefix("ref: ") if head.startswith("ref: refs/heads/") else None
        _require(branch or re.fullmatch("[0-9a-f]{40}", head))
        # 再作成された同名の作業先を、以前の登録と結び付けない。
        identity = [admin.name, branch]
        for entry in (repo, repo / ".git", admin, tree, tree / ".git", admin / "gitdir"):
            info = entry.lstat()
            identity.extend((info.st_dev, info.st_ino))
            if stat.S_ISREG(info.st_mode):
                identity.append(info.st_ctime_ns)
        locked = "*" in locks or admin.name in locks or (admin / "locked").exists()
        if branch:
            branches[branch] += 1
        result[path] = dict(identity=identity, locked=locked)
    for info in result.values():
        info["shared_branch"] = branches[info["identity"][1]] > 1
    return result


def register(ledger, *, repository, path, dispatch_id, purpose, artifact_ref,
             retention, integration_ref, shared):
    """割当の起動前に登録する。パスは案件ルート相対。保持条件と成果物は後から変更しない。"""
    if (not identifier(dispatch_id) or not identifier(artifact_ref) or type(shared) is not bool
            or retention not in ("temporary", "long_term")
            or not isinstance(purpose, str) or not purpose.strip() or not purpose.isprintable()
            or not isinstance(integration_ref, str) or not integration_ref.startswith("refs/heads/")
            or not integration_ref.isprintable()):
        raise Hold("invalid_registration", "worktree")
    with ledger._transaction(dispatch_id=dispatch_id) as db:
        task = ledger._current(db, dispatch_id)
        rid, tid = task["request_id"], task["task_id"]
        active(db, rid)
        if task["state"] != "assigned":
            raise Deny("already_started", "task.state")
        dispatch = one(db, "SELECT * FROM dispatches WHERE id=?", dispatch_id)
        body = json.loads(dispatch["body"])
        owner = body["recipient"]
        project = ledger.project
        member = project["members"][owner]
        tree = _area(project, path)
        root = Path(project["root"])
        if (owner != task_for(project, tid)["owner"] or member["session"] != dispatch["owner_session"]
                or not tree.is_relative_to(root / body["payload"]["scope_ref"])
                or not tree.is_relative_to(root / member["grants"]["edit"])):
            raise Deny("outside_assignment", "worktree.path")
        try:
            info = _inventory(project, repository).get(path)
            _require(info and integration_ref != info["identity"][1])
            _git(tree, "check-ref-format", integration_ref)
            initial = _sha(_git(tree, "rev-parse", "--verify", "HEAD^{commit}"))
        except (OSError, ValueError, _Unavailable):
            raise Hold("invalid_worktree", "worktree") from None
        record = dict(repository=repository, path=path, request_id=rid, task_id=tid,
                      dispatch_id=dispatch_id, owner=owner, owner_generation=task["owner_generation"],
                      purpose=purpose, artifact_ref=artifact_ref, retention=retention,
                      integration_ref=integration_ref, shared=shared, identity=info["identity"],
                      initial_sha=initial)
        db.execute("""CREATE TABLE IF NOT EXISTS worktrees (
                      path TEXT PRIMARY KEY, repository TEXT NOT NULL, registration TEXT NOT NULL)""")
        prior = db.execute("SELECT registration FROM worktrees WHERE path=?", (path,)).fetchone()
        if prior:
            if prior[0] != encode(record):
                raise Deny("worktree_conflict", "worktree.path")
        else:
            db.execute("INSERT INTO worktrees VALUES (?,?,?)", (path, repository, encode(record)))
            ledger._event(db, "worktree_registered", rid, dispatch_id, evidence=artifact_ref)
        return record


def _changes(tree, head):
    """インデックスのキャッシュを信用せず、全ファイルを HEAD とバイト単位で照合する。"""
    expected = {}
    indexed = []
    directories = set()
    for raw in _records(_git(tree, "ls-tree", "-rz", head)):
        meta, name = raw.split(b"\t", 1)
        mode, kind, oid = meta.split()
        _require(mode in (b"100644", b"100755") and kind == b"blob")
        indexed.append(b"H " + mode + b" " + oid + b" 0\t" + name)
        relative = Path(os.fsdecode(name))
        directories.update(relative.parents)
        expected[relative] = (mode, oid)
    if _records(_git(tree, "ls-files", "-vz", "--stage")) != indexed:
        return "index_changed"
    for folder, dirs, files in tree.walk(on_error=_raise):
        if any((folder / name).relative_to(tree) not in directories for name in dirs):
            return "untracked_or_ignored"
        for name in files:
            path = folder / name
            relative = path.relative_to(tree)
            if relative == Path(".git"):
                continue
            if relative not in expected:
                return "untracked_or_ignored"
            mode, oid = expected.pop(relative)
            st = _file(path)
            # Git の SHA-1 blob 形式。作業内容そのものを外部のコマンドに渡さない。
            digest = hashlib.sha1(f"blob {st.st_size}\0".encode(), usedforsecurity=False)
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(65536), b""):
                    digest.update(chunk)
            if (digest.hexdigest().encode() != oid or bool(st.st_mode & stat.S_IXUSR) != (mode == b"100755")
                    or st.st_ctime_ns != _file(path).st_ctime_ns):
                return "modified"
    if expected:
        return "modified"


def _inspect(root, record, info, target):
    if not info:
        return ["missing_worktree"]
    if info["identity"] != record["identity"]:
        return ["identity_changed"]
    if info["locked"]:
        return ["locked"]
    if info["shared_branch"]:
        return ["shared"]
    admin_id, branch = info["identity"][:2]
    admin = root / record["repository"] / ".git/worktrees" / admin_id
    busy = ("MERGE_HEAD", "MERGE_MSG", "AUTO_MERGE", "CHERRY_PICK_HEAD", "REVERT_HEAD",
            "BISECT_LOG", "BISECT_START", "REBASE_HEAD",
            "rebase-merge", "rebase-apply", "sequencer", "refs/bisect", "refs/worktree")
    if any((admin / item).exists() for item in busy):
        return ["git_in_progress"]
    _file(admin / "index")
    tree = root / record["path"]
    ref = record["integration_ref"]
    head = _sha(_git(tree, "rev-parse", "--verify", "HEAD^{commit}"))
    if branch:
        _require(_tip(tree, branch) == head)
    tip = _tip(tree, ref)
    reasons = []
    if head != target:
        reasons.append("revision_mismatch")
    if not _git(tree, "merge-base", "--is-ancestor", head, tip, ancestry=True):
        reasons.append("unmerged")
    if change := _changes(tree, head):
        reasons.append(change)
    if reasons:
        return reasons
    # 統合先から読めない履歴や、HEAD を動かした際に残った未統合コミットも保護。
    objects = _git(tree, "rev-list", "--objects", "--no-object-names", "--missing=print", tip)
    reachable = set(objects.splitlines())
    _require(head.encode() in reachable and all(re.fullmatch(b"[0-9a-f]{40}", oid) for oid in reachable))
    if record["initial_sha"].encode() not in reachable:
        return ["unmerged"]
    log = admin / "logs/HEAD"
    _file(log)
    history = log.read_bytes().splitlines()
    _require(history)
    for entry in history:
        old, new, _ = entry.split(b" ", 2)
        if new not in reachable or (old != b"0" * 40 and old not in reachable):
            return ["unmerged"]
    _require(new == head.encode())
    _require(_sha(_git(tree, "rev-parse", "--verify", "HEAD^{commit}")) == head)
    _require(_tip(tree, ref) == tip)
    return []


@contextmanager
def _snapshot(ledger):
    """閲覧で登録の更新や失効の処理を起こさない。現 Hub の既存の案件 DB だけを読む。"""
    project = ledger._check_hub()
    if ledger.path != Path(project["store"]) / "thinkrelay.sqlite3":
        raise Hold("ledger_mismatch", "registry.store")
    try:
        ledger._files(False)
        with closing(sqlite3.connect(ledger.path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            if db.execute("PRAGMA user_version").fetchone()[0] != storage.LEDGER_VERSION:
                raise Hold("unsupported_ledger", "ledger")
            current = one(db, "SELECT * FROM registry_versions ORDER BY epoch DESC LIMIT 1")
            if current["registration"] != encode(project) or current["epoch"] != ledger._epoch:
                raise Deny("stale_authority", "ledger.registration")
            ledger._authority(db, project, False)
            yield db, project
    except (sqlite3.Error, OSError, TypeError, ValueError, KeyError, IndexError,
            RecursionError, OverflowError) as exc:
        raise Hold("ledger_unavailable", "ledger") from exc


def _protection(db, project, record, observation):
    reasons = []
    rid, tid = record["request_id"], record["task_id"]
    task = one(db, "SELECT * FROM tasks WHERE request_id=? AND task_id=?", rid, tid)
    request = one(db, "SELECT * FROM requests WHERE id=?", rid)
    current = task_for(project, tid)
    grant = project["members"][current["owner"]]["grants"].get("edit")
    if (not grant or not Path(record["path"]).is_relative_to(grant)
            or record["owner"] != current["owner"] or record["owner_generation"] != current["generation"]
            or task["dispatch_id"] != record["dispatch_id"] or task["owner_generation"] != current["generation"]):
        reasons.append("owner_changed")
    if task["state"] != "verified" or request["withdrawn"] or request["conflict"]:
        reasons.append("unverified")
    if not task["artifact_ref"] or task["artifact_ref"] != record["artifact_ref"]:
        reasons.append("uncollected")
    if not task["target_sha"] or task["target_sha"] != current["target_sha"]:
        reasons.append("revision_mismatch")
    if record["retention"] != "temporary":
        reasons.append("retained")
    if record["shared"] is not False:
        reasons.append("shared")
    if (not isinstance(observation, dict) or observation.keys() != {"running", "shared"}
            or any(type(value) is not bool for value in observation.values())):
        reasons.append("observation_unknown")
    else:
        if observation["running"]:
            reasons.append("running")
        if observation["shared"] and "shared" not in reasons:
            reasons.append("shared")
    # 同じ範囲を利用中の別の割当がある場合は、外部観測が「専用」でも保護する。
    others = db.execute("""SELECT d.body FROM tasks t JOIN dispatches d ON t.dispatch_id=d.id
                           WHERE d.id<>? AND t.state NOT IN ('verified', 'cancelled', 'failed')""",
                        (record["dispatch_id"],))
    # 割当で検査済みの scope_ref は相対・絶対の両方がある。案件ルート基準で比較する。
    root = Path(project["root"])
    tree = root / record["path"]
    if any(overlap(tree, root / json.loads(row[0])["payload"]["scope_ref"]) for row in others):
        reasons.append("scope_in_use")
    return reasons, task["target_sha"]


def _entry(record, reasons):
    public = {key: value for key, value in record.items() if key != "identity"}
    return dict(public, reasons=list(dict.fromkeys(reasons)))


def preview(ledger, *, repository, observations=None):
    """各パスについて信頼した観測 running と shared を毎回渡す。欠落・不明は保護。"""
    with _snapshot(ledger) as (db, project):
        return _preview(db, project, repository=repository, observations=observations)


def _preview(db, project, *, repository, observations):
    """現 Hub の権限と案件を照合した読み取りまたは検証中の取引から呼ぶ。"""
    records = {}
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='worktrees'").fetchone():
        for path, raw in db.execute("SELECT path,registration FROM worktrees WHERE repository=?",
                                    (repository,)):
            record = json.loads(raw)
            if record["path"] != path or record["repository"] != repository:
                raise Hold("invalid_registration", "worktree")
            records[path] = record
    try:
        inventory = _inventory(project, repository)
    except (OSError, ValueError, Refusal, _Unavailable):
        protected = [dict(path=repository, reasons=["git_unavailable"])]
        protected.extend(_entry(records[path], ["git_unavailable"]) for path in sorted(records))
        return dict(candidates=[], protected=protected)
    candidates, protected = [], [dict(path=repository, reasons=["primary"])]
    for path in sorted(inventory.keys() | records.keys()):
        if path not in records:
            protected.append(dict(path=path, reasons=["unregistered"]))
            continue
        record = records[path]
        observation = observations.get(path) if isinstance(observations, dict) else None
        reasons, target = _protection(db, project, record, observation)
        try:
            reasons.extend(_inspect(Path(project["root"]), record, inventory.get(path), target))
        except (OSError, ValueError, _Unavailable):
            reasons.append("git_unavailable")
        if reasons:
            protected.append(_entry(record, reasons))
        else:
            candidates.append(_entry(record, ["verified", "collected", "integrated", "clean",
                                              "idle", "exclusive", "unlocked"]))
    if candidates:
        try:
            _require(_inventory(project, repository) == inventory)
        except (OSError, ValueError, Refusal, _Unavailable):
            protected.extend(dict(row, reasons=["git_unavailable"]) for row in candidates)
            candidates = []
    return dict(candidates=candidates, protected=protected)
