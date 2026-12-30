"""一時的な専用領域と合成した原本で継承境界を検査する。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from thinkrelay.continuity import audit, process, record_output
from thinkrelay.continuity_schema import validate_binding, validate_current
from thinkrelay.validation import Hold


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        self.store = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.store / "continuity.sqlite3"
        self.binding = dict(project_id="private-project", repo_id="private-repo",
                            worktree_id="private-tree", session_id="private-session", product="codex")
        self.key = dict(store=self.store, binding=self.binding, boundary_id="private-boundary", sequence=1)
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        self.source = dict(head="a" * 40, dirty="b" * 64, decision_ref="private-decision",
                           task_ref="private-task", decision_version=1, allowed=1, revoked=False,
                           run_version=1, used=0, completion_ref=None, pending=[],
                           context_refs=["private-context"])

    def call(self, stage, **overrides):
        args = dict(self.key, clock=lambda: self.now, ttl_seconds=600, read=lambda: self.source)
        args.update(overrides)
        result = process(stage=stage, **args)
        self.assertEqual(result["execution_candidates"], [])
        self.assertEqual("current" in result, result["notify"])
        return result

    def output(self):
        record_output(**self.key, clock=lambda: self.now)

    def test_post_does_not_notify_or_cache_content_for_resume(self):
        self.assertEqual(self.call("pre")["status"], "saved")
        post = self.call("post")
        self.assertEqual(post["status"], "verified")
        self.assertFalse(post["notify"])
        self.source.update(run_version=2, used=1, completion_ref="private-completion")
        restored = self.call("unattended")
        self.assertEqual((restored["status"], restored["reason"]), ("refreshed", "run_updated"))
        self.assertEqual(restored["current"], dict(self.source, remaining=0))
        self.assertFalse(self.call("resume")["notify"])
        self.assertFalse(any(e["output"] == "emitted" for e in audit(**self.key)))
        self.output()
        self.output()
        history = audit(**self.key)
        self.assertEqual(sum(e["generated"] for e in history), 1)
        self.assertEqual(sum(e["output"] == "emitted" for e in history), 1)
        self.assertTrue(all(e["delivery"] == e["decision"] == "unknown" for e in history))
        self.assertNotIn("private-", json.dumps(history))
        self.assertNotIn(b"private-", self.db.read_bytes())

    def test_resume_without_post_and_no_duplicate_on_output_loss(self):
        self.call("pre")
        with self.assertRaisesRegex(Hold, "not_generated"):
            self.output()
        result = self.call("resume")
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["current"]["remaining"], 1)
        for stage in ("post", "resume", "unattended"):
            self.assertFalse(self.call(stage)["notify"])
        self.assertEqual([e["output"] for e in audit(**self.key) if e["generated"]], ["unknown"])

    def test_latest_references_only(self):
        for index, (field, value, reason) in enumerate([
            ("head", "c" * 40, "head_changed"), ("dirty", "d" * 64, "dirty_changed"),
            ("revoked", True, "decision_updated"), ("pending", ["unresolved"], "messages_updated"),
            ("context_refs", ["new-context"], "context_updated"),
        ], 1):
            key = dict(sequence=index, boundary_id=f"b{index}")
            self.source["task_ref"] = f"task{index}"
            self.call("pre", **key)
            changed = dict(self.source, **{field: value})
            if field == "revoked":
                changed["decision_version"] += 1
            restored = self.call("resume", **key, read=lambda: changed)
            self.assertEqual((restored["status"], restored["reason"]), ("refreshed", reason))
            self.assertEqual(restored["current"], dict(changed, remaining=int(field != "revoked")))

    def test_pre_replay_does_not_extend_expiry_or_overwrite_saved_versions(self):
        self.call("pre")
        self.now += timedelta(seconds=599)
        self.source.update(decision_version=2, revoked=True)
        self.assertEqual(self.call("pre", ttl_seconds=900)["reason"], "duplicate_pre")
        self.assertEqual(self.call("post")["status"], "refreshed")
        self.now += timedelta(seconds=1)
        result = self.call("resume", ttl_seconds=900)
        self.assertEqual(result["status"], "fresh_only")
        self.assertEqual(result["current"]["remaining"], 0)
        self.assertEqual(self.call("pre")["reason"], "late_pre")

    def test_expired_snapshot_requires_stable_fresh_data(self):
        self.call("pre")
        self.now += timedelta(seconds=1)
        self.assertEqual(self.call("post", ttl_seconds=1)["status"], "fresh_only")
        self.assertEqual(self.call("resume", read=lambda: {})["status"], "skipped")
        self.assertEqual(self.call("unattended")["status"], "fresh_only")

    def test_missing_and_reordered(self):
        read = Mock()
        self.assertEqual(self.call("post", read=read)["reason"], "missing_snapshot")
        self.assertEqual(self.call("pre", read=read)["reason"], "late_pre")
        self.assertEqual(self.call("resume", read=read)["status"], "skipped")
        read.assert_not_called()

    def test_interrupted_save_is_not_complete_and_old_boundary_stays_stale(self):
        self.call("pre")
        key = dict(sequence=2, boundary_id="next")
        with self.assertRaises(SystemExit):
            self.call("pre", **key, read=Mock(side_effect=SystemExit()))
        self.assertEqual(self.call("resume")["reason"], "stale_boundary")
        self.assertEqual(self.call("resume", **key)["reason"], "incomplete_snapshot")
        self.assertEqual(self.call("pre", **key)["reason"], "late_pre")

    def test_late_output_never_rolls_back_the_boundary(self):
        self.call("pre")
        self.assertTrue(self.call("resume")["notify"])
        key = dict(sequence=2, boundary_id="next")
        self.call("pre", **key)
        self.assertEqual(self.call("resume")["reason"], "stale_boundary")
        self.output()
        self.assertEqual(self.call("resume")["reason"], "stale_boundary")
        self.assertTrue(self.call("resume", **key)["notify"])

    def test_wrong_scope_never_reads_source_or_discloses_content(self):
        self.call("pre")
        read = Mock()
        for field in self.binding:
            other = dict(self.binding, **{field: "claude" if field == "product" else "another"})
            result = self.call("resume", binding=other, read=read)
            self.assertEqual(result["status"], "skipped")
            self.assertEqual(result["reason"], field.removesuffix("_id") + "_mismatch")
            self.assertNotIn("private-", json.dumps(result))
        self.assertEqual(self.call("resume", boundary_id="wrong", read=read)["reason"], "boundary_mismatch")
        self.assertEqual(self.call("resume", sequence=2, read=read)["reason"], "sequence_mismatch")
        read.assert_not_called()
        for arg in ({}, {"product": "claude"}, {"session_id": "another"}):
            binding = dict(self.binding, **arg)
            self.assertEqual(self.call("pre", binding=binding)["status"], "saved")
            self.assertTrue(self.call("resume", binding=binding)["notify"])

    def test_concurrent_resumes_share_one_generation(self):
        self.call("pre")
        barrier = Barrier(8, timeout=10)

        def resume(index):
            barrier.wait()
            return self.call("unattended" if index % 2 else "resume")

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(resume, range(8)))
        self.assertTrue(all(r["status"] == "verified" for r in results))
        self.assertEqual(sum(r["notify"] for r in results), 1)
        self.assertEqual(sum(e["generated"] for e in audit(**self.key)), 1)

    def test_mutating_adapter_and_bounded_retries(self):
        self.call("pre")

        def mutate():
            self.source["pending"].append(f"m{len(self.source['pending'])}")
            return self.source

        read = Mock(side_effect=mutate)
        self.assertEqual(self.call("resume", read=read)["status"], "retry")
        self.assertEqual(read.call_count, 6)
        self.assertTrue(self.call("resume")["notify"])

    def test_time_budget_and_source_changed(self):
        read = Mock(return_value=self.source)
        with patch("thinkrelay.continuity.time") as timer:
            timer.monotonic.side_effect = [0, 0, 6]
            self.assertEqual(self.call("pre", read=read)["status"], "retry")
        self.assertEqual(read.call_count, 1)
        read = Mock(side_effect=[Hold("source_changed", "current"), self.source, self.source])
        self.assertEqual(self.call("pre", read=read)["status"], "saved")
        self.assertEqual(read.call_count, 3)

    def test_clock_reversal_during_or_between_calls(self):
        self.call("pre")
        self.now += timedelta(seconds=12)
        self.call("post")
        self.now -= timedelta(seconds=1)
        self.assertEqual(self.call("resume")["reason"], "clock_reversed")
        self.now += timedelta(seconds=2)
        clock = Mock(side_effect=[self.now, self.now - timedelta(seconds=1)])
        self.assertEqual(self.call("resume", clock=clock)["reason"], "clock_reversed")
        self.assertEqual(self.call("resume", clock=datetime.now)["reason"], "invalid_clock")
        self.assertTrue(self.call("resume")["notify"])

    def test_rollback_from_post_never_restores_permission(self):
        for index, changes in enumerate([
            dict(decision_version=2), dict(run_version=2), dict(run_version=2, used=1),
            dict(decision_version=2, revoked=True), dict(decision_version=2, allowed=0)
        ], 1):
            key = dict(sequence=index, boundary_id=f"b{index}")
            self.source["task_ref"] = f"task{index}"
            self.call("pre", **key)
            self.assertEqual(self.call("post", **key, read=lambda: dict(self.source, **changes))["status"],
                             "refreshed")
            held = self.call("resume", **key)
            self.assertEqual(held["status"], "skipped")
            self.assertEqual(held["reason"], "version_reversed")
            self.assertNotIn("current", held)

    def assert_conflict(self, stage, **key):
        result = self.call(stage, **key)
        self.assertEqual((result["status"], result["reason"]), ("skipped", "version_conflict"))
        self.assertFalse(result["notify"])
        self.assertNotIn("current", result)

    def test_new_run_cannot_mask_allowance_change_at_same_decision_version(self):
        self.call("pre")
        self.source.update(allowed=2, run_version=2, used=1)
        self.assert_conflict("resume")
        self.source["allowed"] = 1
        self.assert_conflict("unattended")
        self.source["decision_version"] = 2
        result = self.call("resume")
        self.assertEqual(result["status"], "refreshed")
        self.assertEqual(result["current"]["remaining"], 0)

    def test_post_completion_reference_is_bound_to_run_version(self):
        self.call("pre")
        self.source.update(run_version=2, used=1, completion_ref="private-R2")
        self.assertEqual(self.call("post")["reason"], "run_updated")
        self.source["completion_ref"] = None
        self.assert_conflict("resume")
        self.source.update(decision_version=2, completion_ref="private-R2")
        self.assert_conflict("resume")
        self.source.update(run_version=3, completion_ref="private-R3")
        self.assertEqual(self.call("resume")["current"]["completion_ref"], "private-R3")
        self.assertNotIn(b"private-", self.db.read_bytes())

    def test_conflicting_revocation_survives_old_value_and_next_boundary(self):
        self.call("pre")
        self.source["revoked"] = True
        self.assert_conflict("post")
        self.source["revoked"] = False
        self.assert_conflict("resume")
        key = dict(boundary_id="next", sequence=2)
        self.assert_conflict("pre", **key)
        self.source.update(decision_version=2, revoked=True)
        self.assertEqual(self.call("pre", **key)["status"], "saved")
        self.assertEqual(self.call("resume", **key)["current"]["remaining"], 0)

    def test_each_conflicting_side_needs_a_new_version(self):
        self.call("pre")
        self.source.update(used=1, revoked=True)
        self.assert_conflict("post")
        self.source.update(decision_version=2, used=0)
        self.assert_conflict("resume")
        self.source.update(run_version=2, used=1)
        self.assertTrue(self.call("resume")["notify"])
        self.assertFalse(self.call("resume")["notify"])

    def test_used_change_with_only_new_decision_is_not_an_authorized_run(self):
        self.call("pre")
        self.source.update(decision_version=2, allowed=2, used=1)
        self.assert_conflict("unattended")
        self.source["used"] = 0
        self.assert_conflict("post")
        self.source.update(run_version=2, used=1)
        self.assertEqual(self.call("resume")["current"]["remaining"], 1)

    def test_next_boundary_respects_prior_observations_only_for_the_same_subject(self):
        self.call("pre")
        self.source.update(used=1, run_version=2)
        self.assertEqual(self.call("post")["status"], "refreshed")
        self.source.update(used=0, run_version=1)
        key = dict(sequence=2, boundary_id="next")
        result = self.call("pre", **key)
        self.assertEqual((result["status"], result["reason"]), ("skipped", "version_reversed"))
        self.assertEqual(self.call("resume", **key)["reason"], "incomplete_snapshot")

        # 製品とセッションをまたいで他の観測値を適用しない。
        for override in ({"session_id": "other"}, {"product": "claude"}):
            other = dict(key, binding=dict(self.binding, **override))
            self.assertEqual(self.call("pre", **other)["status"], "saved")
            self.assertTrue(self.call("resume", **other)["notify"])
        for index, field in enumerate(("task_ref", "decision_ref"), 3):
            source = dict(self.source, **{field: "other"})
            self.assertEqual(self.call("pre", sequence=index, boundary_id=f"b{index}",
                                       read=lambda: source)["status"], "saved")
        self.source.update(run_version=2)
        result = self.call("pre", sequence=5, boundary_id="b5")
        self.assertEqual((result["status"], result["reason"]), ("skipped", "version_conflict"))

    def test_binding_must_remain_stable_while_reading(self):
        self.call("pre")

        def change_session():
            self.binding["session_id"] = "another"
            return self.source

        self.assertEqual(self.call("resume", read=change_session)["reason"], "binding_changed")
        self.assertEqual(self.call("resume")["reason"], "session_mismatch")

    def test_fixed_source_error_labels_only(self):
        self.call("pre")
        for reason in ("tracked_private", "nested_project", "invalid_current", "inconsistent_usage"):
            read = Mock(side_effect=Hold(reason, "private-details"))
            self.assertEqual(self.call("post", read=read)["reason"], reason)
        for error in (Hold("private-error", "private-full-input"), ValueError("private-text")):
            result = self.call("resume", read=Mock(side_effect=error))
            self.assertEqual(result["reason"], "source_unavailable")
            self.assertFalse(result["notify"])
        self.assertNotIn(b"private-", self.db.read_bytes())

    def test_strict_binding_and_snapshot_fields(self):
        for field, value in [("project_id", None), ("repo_id", "/elsewhere"),
                             ("session_id", "x\ny"), ("product", "other"), ("extra", "x")]:
            with self.subTest(field=field), self.assertRaises(Hold):
                validate_binding(dict(self.binding, **{field: value}), "abc")
        for field, value in [
            ("head", "A" * 40), ("dirty", "1234"), ("decision_ref", "a b"), ("task_ref", 1),
            ("allowed", True), ("allowed", 2**63), ("used", -1), ("used", 2),
            ("revoked", 0), ("decision_version", 0), ("run_version", False),
            ("completion_ref", ""), ("pending", ["a", "a"]), ("pending", "abc"),
            ("context_refs", [str(i) for i in range(257)]), ("context_refs", [1]),
            ("private-input", "private-text"),
        ]:
            with self.subTest(field=field), self.assertRaises(Hold):
                validate_current(dict(self.source, **{field: value}))
        self.assertIsNone(validate_current(dict(self.source, allowed=2**63 - 1,
                                                pending=[str(i) for i in range(256)])))
        for kwargs in [dict(sequence=True), dict(sequence=0), dict(ttl_seconds=0),
                       dict(ttl_seconds=1.5), dict(boundary_id="x/y")]:
            with self.assertRaises(Hold):
                self.call("pre", **kwargs)
        self.assertFalse(self.db.exists())

    def test_earlier_store_is_not_reused_or_modified(self):
        self.call("pre")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("PRAGMA user_version=1")
        previous = self.db.read_bytes()
        read = Mock()
        result = self.call("resume", read=read)
        self.assertEqual((result["status"], result["reason"]), ("skipped", "unsupported_store"))
        self.assertFalse(result["notify"])
        read.assert_not_called()
        self.assertEqual(self.db.read_bytes(), previous)

    def test_ledger_damage_does_not_reopen_notification(self):
        self.call("pre")
        self.assertTrue(self.call("resume")["notify"])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE events SET body='{}' WHERE id=(SELECT max(id) FROM events)")
        read = Mock()
        self.assertEqual(self.call("unattended", read=read)["reason"], "corrupt_store")
        read.assert_not_called()
        with self.assertRaisesRegex(Hold, "corrupt_store"):
            self.output()

    def test_binding_to_storage_directory(self):
        self.call("pre")
        target = Path(self.enterContext(TemporaryDirectory()))
        copied = target / self.db.name
        with os.fdopen(os.open(copied, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
            f.write(self.db.read_bytes())
        read = Mock()
        self.assertEqual(self.call("resume", store=target, read=read)["reason"], "corrupt_store")
        read.assert_not_called()
        self.assertTrue(self.call("resume")["notify"])

    def test_private_location_and_link_checks(self):
        parent = Path(self.enterContext(TemporaryDirectory()))
        link = parent / "alias"
        link.symlink_to(self.store, target_is_directory=True)
        self.assertEqual(self.call("pre", store=link)["reason"], "unsafe_store")
        public = parent / "public"
        public.mkdir()
        public.chmod(0o755)
        self.assertEqual(self.call("pre", store=public)["reason"], "unsafe_store")
        self.assertFalse(self.db.exists())
        self.call("pre")
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)
        os.link(self.db, parent / "shared")
        self.assertEqual(self.call("resume")["reason"], "unsafe_store")

    def test_existing_symlink_side_file_is_not_used(self):
        self.call("pre")
        target = Path(self.enterContext(TemporaryDirectory())) / "other"
        target.write_bytes(b"untouched")
        self.db.with_suffix(".sqlite3-journal").symlink_to(target)
        self.assertEqual(self.call("resume")["reason"], "unsafe_store")
        self.assertEqual(target.read_bytes(), b"untouched")
