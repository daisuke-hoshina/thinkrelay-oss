"""案件ごとに単一の SQLite 台帳を開き、Hub の変更を直列化する。"""

import json
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .messages import authorize, encode
from .progress import monitor
from .validation import Deny, Hold, Refusal, identifier


LEDGER_VERSION = 6
SCHEMA = f"""
BEGIN IMMEDIATE;
PRAGMA user_version = {LEDGER_VERSION};
CREATE TABLE authority (
    project TEXT PRIMARY KEY, root TEXT, store TEXT, hub TEXT, owner TEXT, workers TEXT, readers TEXT
);
CREATE TABLE registry_versions (epoch INTEGER PRIMARY KEY, registration TEXT);
CREATE TABLE requests (
    id TEXT PRIMARY KEY, body TEXT, withdrawn INTEGER DEFAULT 0, conflict TEXT, policy TEXT, partner TEXT
);
CREATE TABLE tasks (
    request_id TEXT, task_id TEXT, state TEXT DEFAULT 'created', dispatch_id TEXT UNIQUE,
    attempt INTEGER, owner_generation INTEGER, launch_id TEXT, run_id TEXT,
    evidence_ref TEXT, artifact_ref TEXT,
    result_id TEXT, target_sha TEXT, review_ref TEXT, tests_ref TEXT, hold_reason TEXT,
    PRIMARY KEY (request_id, task_id)
);
CREATE TABLE messages (
    id TEXT PRIMARY KEY, body TEXT, comparison TEXT, original_id TEXT, epoch INTEGER NOT NULL
);
CREATE INDEX deliveries ON messages(comparison);
CREATE TABLE dispatches (
    id TEXT PRIMARY KEY, body TEXT, owner_session TEXT, request_id TEXT, first_sent_at TEXT NOT NULL,
    ack_at TEXT, receipt_at TEXT, progress_ref TEXT, reconcile_started_at TEXT,
    investigation TEXT, escalated_at TEXT
);
CREATE TABLE reviews (
    review_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, revision INTEGER NOT NULL,
    snapshot TEXT, previous_id TEXT UNIQUE, fix_ref TEXT, max_revisions INTEGER, separation TEXT,
    reviewer TEXT, profile TEXT, additional_cost INTEGER, state TEXT DEFAULT 'pending',
    receipt_id TEXT, verdict TEXT, evidence_ref TEXT, findings TEXT DEFAULT '[]', UNIQUE(request_id, revision)
);
CREATE TABLE profiles (dispatch_id TEXT, record TEXT);
CREATE INDEX profile_history ON profiles(dispatch_id);
CREATE TABLE claims (
    dispatch_id TEXT, attempt INTEGER, request_id TEXT, task_id TEXT, launch_id TEXT UNIQUE, hub TEXT,
    PRIMARY KEY (dispatch_id, attempt), UNIQUE (request_id, task_id, attempt)
);
CREATE TABLE outbox (id TEXT PRIMARY KEY, body TEXT, sent_at TEXT);
CREATE TABLE events (
    time TEXT, request_id TEXT, dispatch_id TEXT, message_id TEXT, action TEXT,
    evidence_ref TEXT, reason TEXT, review_id TEXT, verdict TEXT
);
CREATE TABLE governance_clock (id INTEGER PRIMARY KEY CHECK(id=1), observed TEXT NOT NULL);
CREATE TABLE decisions (
    id TEXT PRIMARY KEY, source_ref TEXT NOT NULL UNIQUE, request_id TEXT NOT NULL,
    body TEXT NOT NULL, partner TEXT NOT NULL, actor TEXT NOT NULL, epoch INTEGER NOT NULL,
    revoked_by TEXT
);
CREATE TABLE runs (
    run_id TEXT PRIMARY KEY, decision_id TEXT NOT NULL, logical_key TEXT NOT NULL UNIQUE,
    job TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('reserved','cancelled','unknown','failed','verified')),
    external_id TEXT UNIQUE, evidence_ref TEXT UNIQUE, receipt TEXT, reason TEXT
);
CREATE INDEX decision_runs ON runs(decision_id);
CREATE TABLE governance_events (
    time TEXT NOT NULL, action TEXT NOT NULL, decision_id TEXT, run_id TEXT,
    request_id TEXT, outcome TEXT NOT NULL, reason TEXT, evidence_ref TEXT, cost_observation TEXT
);
CREATE INDEX cost_holds ON governance_events(decision_id) WHERE cost_observation IS NOT NULL;
"""


def one(db, sql, *args):
    row = db.execute(sql, args).fetchone()
    if row is None:
        raise Deny("missing_reference", "ledger")
    return row


def active(db, request_id):
    row = one(db, "SELECT * FROM requests WHERE id=?", request_id)
    if row["withdrawn"]:
        raise Deny("withdrawn", "request")
    if row["conflict"]:
        raise Hold("conflict_pending", "request")
    return row


def delivery(db, message, canonical):
    """通常便と固定版の判定便で同一の便 ID・再送検査を使う。"""
    key = message["message_id"]
    comparison = encode({k: v for k, v in canonical.items() if k not in ("message_id", "sent_at")})
    previous = db.execute("SELECT comparison FROM messages WHERE id=?", (key,)).fetchone()
    if previous:
        if previous[0] != comparison:
            raise Hold("message_conflict", "message.message_id")
        return True
    if db.execute("SELECT 1 FROM outbox WHERE id=?", (key,)).fetchone():
        raise Hold("message_conflict", "message.message_id")
    original = db.execute("SELECT original_id FROM messages WHERE comparison=? LIMIT 1",
                          (comparison,)).fetchone()
    db.execute("INSERT INTO messages VALUES (?,?,?,?,(SELECT max(epoch) FROM registry_versions))",
               (key, encode(message), comparison, original[0] if original else key))
    return original is not None


def profile_for(db, dispatch_id):
    row = db.execute("SELECT record FROM profiles WHERE dispatch_id=? ORDER BY rowid DESC LIMIT 1",
                     (dispatch_id,)).fetchone()
    return json.loads(row[0]) if row else None


def record_profile(db, dispatch_id, profile):
    db.execute("INSERT INTO profiles VALUES (?,?)", (dispatch_id, encode(profile)))


def _review_change(before, after, reviewer):
    """登録の版は案件全体で管理し、失効は当該判定に関わる変更に限る。"""
    if any(before["task"][key] != after["task"][key] for key in ("base_sha", "target_sha")):
        return "revision_mismatch"
    if before["inbox"] != after["inbox"]:
        return "changed_inbox"
    name, session = reviewer["member_id"], reviewer["session"]
    if before["members"].get(name) != after["members"].get(name):
        return "changed_reviewer"
    if session in after["task"]["implementers"]:
        return "self_review"
    if any(key != name and member["session"] == session for key, member in after["members"].items()):
        return "shared_session"
    old, new = before.get("parallel", {}), after.get("parallel", {})
    if encode(old.get("policy")) != encode(new.get("policy")):
        return "changed_policy"
    # 未登録と空の候補一覧、整数 0 と false も別の条件として比較する。
    def capabilities(config):
        candidates = config.get("capabilities", {})
        return encode(candidates[name]) if name in candidates else None

    if capabilities(old) != capabilities(new):
        return "changed_capabilities"
    return None


class Store:
    def __init__(self, registry, source, *, create=False, clock=None, checkpoint=None):
        self.registry = registry
        self.hub = dict(source) if isinstance(source, dict) else {}
        self.project_id = self.hub.get("project_id")
        self._epoch = None
        self.clock = clock if clock is not None else lambda: datetime.now(UTC)
        self.checkpoint = checkpoint if checkpoint is not None else lambda stage: None
        self.path = Path(self._check_hub()["store"]) / "thinkrelay.sqlite3"
        with self._transaction(create=create) as db:
            if not create:
                monitor(db, self._now())

    def _now(self):
        value = self.clock()
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise Hold("invalid_clock", "clock")
        return value.astimezone(UTC)

    def _time(self):
        return self._now().isoformat(timespec="seconds").replace("+00:00", "Z")

    def _check_hub(self):
        if not identifier(self.project_id):
            raise Hold("invalid_id", "source.project_id")
        try:
            project = self.registry["projects"][self.project_id]
            target = project["store"]
            generation = project["task"]["generation"]
        except (KeyError, TypeError):
            raise Hold("invalid_project", "registry.projects") from None
        authorize(self.registry, self.hub, self.project_id, "hub", "update", target, generation)
        return project

    def _files(self, create):
        if type(create) is not bool:
            raise Hold("invalid_create", "ledger")
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                info = Path(str(self.path) + suffix).lstat()
            except FileNotFoundError:
                if not suffix and not create:
                    raise Hold("missing_ledger", "ledger") from None
                continue
            if create or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise Hold("unsafe_ledger", "ledger")
        if create:
            fd = os.open(self.path, os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)

    def _authority(self, db, project, create):
        # 新しい担当が接続済みなら、古い登録を保持するプロセスも更新できない。
        def stamp(member_id):
            member = project["members"][member_id]
            return [member["generation"], member_id, member["session"], member["product"]]

        hub = stamp(self.hub["member_id"])
        owner = stamp(project["task"]["owner"])
        workers = {
            task_id: stamp(name) + [project["members"][name]["grants"]["edit"]]
            for task_id, name in project.get("parallel", {}).get("owners", {}).items()
        }
        readers = {key: stamp(key) + [member["role"], member["grants"]]
                   for key, member in project["members"].items()
                   if member["role"] in ("reviewer", "thinking_partner")}
        registration = encode(project)
        identity = (self.project_id, project["root"], project["store"])
        if not create:
            rows = db.execute("SELECT * FROM authority LIMIT 2").fetchall()
            if len(rows) != 1 or tuple(rows[0])[:3] != identity:
                raise Hold("ledger_mismatch", "ledger.authority")
            previous = json.loads(rows[0]["workers"])
            if (not isinstance(previous, dict) or bool(previous) != bool(workers)
                    or not previous.keys() <= workers.keys()):
                raise Hold("ledger_mode_mismatch", "ledger.workers")
            for key, old in previous.items():
                if not isinstance(old, list) or len(old) != 5 or type(old[0]) is not int:
                    raise Hold("invalid_authority", "ledger.workers")
                if workers[key] != old and workers[key][0] <= old[0]:
                    raise Deny("stale_authority", "ledger.workers")
            # 登録から外れた担当の旧プロセスでも古い経路を復活させない。
            old_readers = json.loads(rows[0]["readers"])
            if not isinstance(old_readers, dict):
                raise Hold("invalid_authority", "ledger.readers")
            for key, old in old_readers.items():
                if (not identifier(key) or not isinstance(old, list) or len(old) not in (1, 6)
                        or type(old[0]) is not int or old[0] < 1):
                    raise Hold("invalid_authority", "ledger.readers")
                if len(old) == 6 and (old[1] != key or not identifier(old[2])
                                      or not isinstance(old[3], str) or not old[3].strip()
                                      or old[4] not in ("reviewer", "thinking_partner")
                                      or not isinstance(old[5], dict)):
                    raise Hold("invalid_authority", "ledger.readers")
                if key not in readers:
                    readers[key] = [old[0]]
                elif readers[key] != old and readers[key][0] <= old[0]:
                    raise Deny("stale_authority", "ledger.readers")
            changed = previous != workers or old_readers != readers
            for key, new in (("hub", hub), ("owner", owner)):
                old = json.loads(rows[0][key])
                if (not isinstance(old, list) or len(old) != 4 or type(old[0]) is not int
                        or old[0] < 1 or not all(map(identifier, old[1:3]))
                        or not isinstance(old[3], str) or not old[3].strip()):
                    raise Hold("invalid_authority", f"ledger.{key}")
                if new != old:
                    if new[0] <= old[0]:
                        raise Deny("stale_authority", f"ledger.{key}")
                    changed = True
            current = one(db, "SELECT * FROM registry_versions ORDER BY epoch DESC LIMIT 1")
            if registration == current["registration"]:
                self._epoch = current["epoch"]
            else:
                # 既知の版へ戻すときは現行版を確認済みの Hub からだけ変更できる。
                if self._epoch is None:
                    if db.execute("SELECT 1 FROM registry_versions WHERE registration=?",
                                  (registration,)).fetchone():
                        raise Deny("stale_authority", "ledger.registration")
                elif self._epoch != current["epoch"]:
                    raise Deny("stale_authority", "ledger.registration")
                # 操作自体が拒否されても、登録変更による失効は巻き戻さない。
                before = json.loads(current["registration"])
                for review in db.execute("""SELECT review_id,request_id,reviewer FROM reviews
                                            WHERE state IN ('pending','pass')""").fetchall():
                    reason = _review_change(before, project, json.loads(review["reviewer"]))
                    if reason:
                        self._invalidate(db, review, reason)
            if not changed and registration == current["registration"]:
                return
        if create or registration != current["registration"]:
            self._epoch = db.execute("INSERT INTO registry_versions(registration) VALUES (?)",
                                     (registration,)).lastrowid
        db.execute("INSERT OR REPLACE INTO authority VALUES (?,?,?,?,?,?,?)",
                   (*identity, encode(hub), encode(owner), encode(workers), encode(readers)))

    def _event(self, db, action, request_id=None, dispatch_id=None, message_id=None,
               evidence=None, reason=None, *, review_id=None, verdict=None):
        db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)",
                   (self._time(), request_id, dispatch_id, message_id, action, evidence, reason,
                    review_id, verdict))

    def _invalidate(self, db, review, reason):
        """一度失効した版の判定や送信待ちを再利用しない。元の証拠は履歴に残す。"""
        rid, key = review["request_id"], review["review_id"]
        changed = db.execute("""UPDATE reviews SET state='invalidated'
                                WHERE review_id=? AND state IN ('pending', 'pass')""", (key,))
        if changed.rowcount:
            db.execute("""UPDATE tasks SET state='reported', tests_ref=NULL, review_ref=NULL
                          WHERE request_id=? AND review_ref=?""", (rid, key))
            self._event(db, "review_invalidated", rid, review_id=key, reason=reason)

    def _conflict(self, db, reason, request_id, dispatch_id, message_id):
        # 正当な経路で識別子が衝突した場合、先に受領した側も保留する。
        if reason == "message_conflict":
            row = db.execute("""SELECT body FROM messages WHERE id=?
                                UNION ALL SELECT body FROM outbox WHERE id=?""",
                             (message_id, message_id)).fetchone()
        elif reason == "dispatch_conflict":
            row = db.execute("SELECT body FROM dispatches WHERE id=?", (dispatch_id,)).fetchone()
        else:
            row = None
        previous = json.loads(row[0])["request_id"] if row else request_id
        if previous != request_id:
            self._event(db, "hold", previous, dispatch_id, message_id, reason=reason)
        db.execute("UPDATE requests SET conflict=? WHERE id IN (?,?)", (reason, request_id, previous))

    @contextmanager
    def _transaction(self, request_id=None, dispatch_id=None, message_id=None, *, create=False):
        project = self._check_hub()
        if self.path != Path(project["store"]) / "thinkrelay.sqlite3":
            raise Hold("ledger_mismatch", "registry.store")
        try:
            self._files(create)
            uri = self.path.as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA trusted_schema=OFF")
                if create:
                    db.executescript(SCHEMA)
                else:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("PRAGMA user_version").fetchone()[0] != LEDGER_VERSION:
                        raise Hold("unsupported_ledger", "ledger")
                self._authority(db, project, create)
                # 統制の利用開始後に観測した時刻は、個々の操作が拒否されても巻き戻さない。
                if db.execute("SELECT 1 FROM governance_clock").fetchone():
                    db.execute("UPDATE governance_clock SET observed=max(observed, ?)", (self._time(),))
                if request_id or dispatch_id:
                    monitor(db, self._now(), request_id, dispatch_id)
                db.execute("SAVEPOINT operation")
                try:
                    yield db
                    if request_id or dispatch_id:
                        monitor(db, self._now(), request_id, dispatch_id)
                except Refusal as error:
                    # 便の部分的な適用は戻し、保留・拒否の証拠だけは確定する。
                    db.execute("ROLLBACK TO operation")
                    reason = error.args[0]
                    if dispatch_id and not request_id:
                        task = db.execute("SELECT request_id FROM tasks WHERE dispatch_id=?",
                                          (dispatch_id,)).fetchone()
                        request_id = task[0] if task else None
                    self._event(db, error.decision, request_id, dispatch_id, message_id,
                                getattr(error, "evidence_ref", None), reason,
                                review_id=getattr(error, "review_id", None),
                                verdict=getattr(error, "verdict", None))
                    if reason in {"message_conflict", "request_conflict", "dispatch_conflict",
                                  "result_conflict", "review_conflict"}:
                        self._conflict(db, reason, request_id, dispatch_id, message_id)
                    if hasattr(error, "invalid_review"):
                        self._invalidate(db, error.invalid_review, reason)
                    if hasattr(error, "pin_blocked"):
                        self._event(db, "review_blocked", request_id, evidence=error.pin_blocked, reason=reason)
                    if dispatch_id and hasattr(error, "profile"):
                        record_profile(db, dispatch_id, error.profile)
                    if hasattr(error, "cancelled_launch"):
                        changed = db.execute("""UPDATE tasks SET state='cancelled', hold_reason=?
                                                WHERE dispatch_id=? AND state='starting'
                                                AND launch_id=? AND run_id IS NULL""",
                                             (reason, dispatch_id, error.cancelled_launch))
                        if changed.rowcount:
                            self._event(db, "cancelled", request_id, dispatch_id,
                                        evidence=error.cancelled_launch, reason=reason)
                    if (hasattr(error, "profile") or hasattr(error, "blocked_dispatch")
                            or reason in {"cost_unverified", "expired", "dependencies_pending"}):
                        db.execute("""UPDATE tasks SET state='held', hold_reason=?
                                      WHERE dispatch_id=? AND state IN ('assigned','held')""",
                                   (reason, dispatch_id))
                    db.commit()
                    raise
        except (sqlite3.Error, OSError, TypeError, ValueError, KeyError, IndexError,
                RecursionError, OverflowError) as exc:
            raise Hold("ledger_unavailable", "ledger") from exc

    def _status(self, db, request_id):
        request = one(db, "SELECT * FROM requests WHERE id=?", request_id)
        tasks = [dict(row) for row in db.execute("SELECT * FROM tasks WHERE request_id=? ORDER BY rowid",
                                                (request_id,))]
        expected = json.loads(request["body"])["payload"]["task_ids"]
        if not tasks or [task["task_id"] for task in tasks] != expected:
            raise Hold("incomplete_ledger", "ledger.tasks")
        for task in tasks:
            task["profile"] = profile_for(db, task["dispatch_id"])
        states = {task["state"] for task in tasks}
        state = next(iter(states)) if len(states) == 1 else "pending"
        if request["conflict"]:
            state = "held"
        return dict(request_id=request_id, state=state, withdrawn=bool(request["withdrawn"]),
                    complete=state == "verified" and not request["withdrawn"],
                    hold_reason=request["conflict"], tasks=tasks)

    def status(self, request_id):
        with self._transaction() as db:
            return self._status(db, request_id)

    def profile(self, dispatch_id):
        with self._transaction() as db:
            one(db, "SELECT 1 FROM dispatches WHERE id=?", dispatch_id)
            return profile_for(db, dispatch_id)

    def pending(self):
        with self._transaction() as db:
            rows = db.execute("SELECT id FROM requests WHERE withdrawn=0 ORDER BY rowid")
            statuses = (self._status(db, row[0]) for row in rows)
            return [item for item in statuses if not item["complete"]]

    def events(self, request_id):
        with self._transaction() as db:
            return [dict(r) for r in db.execute("SELECT * FROM events WHERE request_id=? ORDER BY rowid",
                                               (request_id,))]

    def _deliverable(self, db, key, raw):
        message = json.loads(raw)
        if (message["message_id"] != key or message["project_id"] != self.project_id
                or message["kind"] not in ("ack", "report")):
            raise Hold("invalid_reply", "ledger.outbox")
        rid = message["request_id"]
        partner = json.loads(one(db, "SELECT partner FROM requests WHERE id=?", rid)[0])
        if partner["member_id"] != message["recipient"]:
            raise Hold("invalid_reply", "ledger.outbox")
        project = self.registry["projects"][self.project_id]
        report = message["kind"] == "report"
        try:
            authorize(self.registry, partner, self.project_id, "thinking_partner",
                      "read_report" if report else "request", project["inbox"], project["task"]["generation"])
        except Deny:
            return None
        if report:
            status = self._status(db, rid)
            if not status["complete"] or message["payload"].get("review_id") != status.get("review_id"):
                return None
        return message

    def outbox(self):
        with self._transaction() as db:
            rows = db.execute("SELECT id,body FROM outbox WHERE sent_at IS NULL ORDER BY rowid")
            return [reply for key, raw in rows if (reply := self._deliverable(db, key, raw))]

    def mark_sent(self, message_id):
        with self._transaction() as db:
            raw = one(db, "SELECT body FROM outbox WHERE id=?", message_id)[0]
            if not self._deliverable(db, message_id, raw):
                raise Deny("inactive_reply", "ledger.outbox")
            db.execute("UPDATE outbox SET sent_at=coalesce(sent_at, ?) WHERE id=?",
                       (self._time(), message_id))
