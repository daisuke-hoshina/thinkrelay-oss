"""M02-B ledger scenarios with a private SQLite store, fake clock and fake launcher."""

import sqlite3
import unittest
from contextlib import chdir, closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from thinkrelay import Ledger
from thinkrelay.validation import Deny, Hold, Refusal


REVISIONS = {"base_sha": "a" * 40, "target_sha": "b" * 40}
CHECKS = dict(artifact_ref="patch", target_sha=REVISIONS["target_sha"], tests_ref="tests")
SAFETY = dict(stopped=True, side_effects_checked=True, authorized=True, safe=True,
              evidence_ref="failure-checked")


def source(member):
    return dict(schema_version=1, project_id="A", member_id=member, session=f"A-{member}",
                generation=2 if member == "s" else 1)


def project(root):
    for name in ("store", "inbox", "src"):
        (root / name).mkdir(mode=0o700)
    members = {}
    for key, role, grants in (
        ("p", "thinking_partner", {"request": "inbox", "read_report": "inbox"}),
        ("h", "hub", {"assign": "store", "update": "store"}),
        ("s", "spoke", {"edit": "src", "submit": "inbox"}),
        ("r", "reviewer", {"inspect": "src", "review": "inbox"}),
    ):
        sender = source(key)
        members[key] = dict(role=role, product="codex", grants=grants,
                            session=sender["session"], generation=sender["generation"])
    return dict(root=str(root), store=str(root / "store"), inbox=str(root / "inbox"),
                members=members, startup=dict(complete=True, hooks=[]),
                task=dict(owner="s", generation=2, implementers=["A-s"], **REVISIONS))


class LedgerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(root))
        self.project = project(root)
        self.registry = dict(schema_version=1, projects={"A": self.project})
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        self.launches = []
        self.ledger = self.open(create=True)
        envelope = dict(schema_version=1, project_id="A", request_id="job",
                        sent_at="2026-01-01T00:00:00Z")
        refs = dict(scope_ref="src", spec_ref="spec", policy_ref="policy",
                    deadline="2026-01-01T01:00:00Z")
        self.request = dict(**envelope, kind="request", message_id="req", reply_to=None,
                            sender="p", recipient="h",
                            payload=dict(**refs, goal_ref="goal", exclusions_ref="excluded",
                                         criteria_ref="criteria", review_required=False,
                                         task_ids=["build"]))
        self.dispatch = dict(**envelope, kind="dispatch", message_id="msg1", reply_to="req",
                             sender="h", recipient="s", task_id="build", dispatch_id="d1",
                             attempt=1, owner_generation=2, payload=dict(**refs, depends_on=[]))

    def open(self, *, hub=None, create=False):
        return Ledger(self.registry, source("h") if hub is None else hub,
                      create=create, clock=lambda: self.now)

    def send(self, message, sender=None):
        return self.ledger.receive(message, source(message["sender"]) if sender is None else sender)

    def assigned(self):
        self.send(self.request)
        self.send(self.dispatch)

    def task(self, name="build"):
        tasks = self.ledger.status("job")["tasks"]
        return next(task for task in tasks if task["task_id"] == name)

    def launch(self, message):
        self.launches.append(message["dispatch_id"])
        return "run-" + message["dispatch_id"]

    def start(self, dispatch="d1", *, cost=0):
        return self.ledger.start(dispatch, self.launch, cost=cost)

    def reply(self, kind, **payload):
        return dict(self.dispatch, kind=kind, message_id=kind, reply_to="msg1", sender="s",
                    recipient="h", payload=payload)

    def result(self, artifact="patch"):
        return self.reply("result", run_id="run-d1", evidence_ref="finished",
                          artifact_ref=artifact, target_sha=REVISIONS["target_sha"])

    def test_request_and_dispatch_redelivery_keep_one_assignment(self):
        for message in (self.request, self.dispatch):
            self.assertIs(self.send(message)["duplicate"], False)
            self.ledger = self.open()
            self.assertIs(self.send(message)["duplicate"], True)
            other = dict(message, message_id="new-" + message["message_id"],
                         sent_at="2026-01-01T00:00:01Z")
            self.assertIs(self.send(other)["duplicate"], True)
        self.assertEqual(len(self.ledger.status("job")["tasks"]), 1)
        self.assertEqual(self.task()["attempt"], 1)
        self.start()
        with self.assertRaises(Refusal):
            self.start()
        self.assertEqual(self.launches, ["d1"])
        self.assertEqual(self.task()["state"], "running")
        self.assertTrue(self.ledger.events("job"))

    def test_dispatch_redelivery_may_reference_only_an_equivalent_request(self):
        self.assigned()
        self.assertTrue(self.send(dict(self.request, message_id="request-copy"))["duplicate"])
        resent = dict(self.dispatch, message_id="dispatch-copy", reply_to="request-copy")
        self.assertTrue(self.send(resent)["duplicate"])
        self.assertEqual(len(self.ledger.status("job")["tasks"]), 1)
        self.send(dict(self.reply("ack"), reply_to="dispatch-copy"))
        self.send(dict(self.request, message_id="unrelated", request_id="other-job"))
        for parent in ("unknown", "unrelated"):
            with self.subTest(parent=parent), self.assertRaises(Deny):
                self.send(dict(self.dispatch, message_id=f"bad-{parent}", reply_to=parent))
        self.assertEqual(self.task()["dispatch_id"], "d1")
        self.assertEqual(self.task()["attempt"], 1)

    def test_request_content_conflict_is_not_a_resend(self):
        self.assigned()
        changed = dict(self.request["payload"], task_ids=["other"])
        for message_id in ("different", "req"):
            with self.subTest(message_id=message_id), self.assertRaises(Hold):
                self.send(dict(self.request, message_id=message_id, payload=changed))
        self.assertEqual([t["task_id"] for t in self.ledger.status("job")["tasks"]], ["build"])
        self.assertEqual(self.ledger.status("job")["state"], "held")
        self.assertTrue(self.ledger.status("job")["hold_reason"])
        with self.assertRaises(Refusal):
            self.start()
        self.assertEqual(self.launches, [])

    def test_only_authenticated_collision_holds_both_requests(self):
        self.assigned()
        self.send(dict(self.request, request_id="other", message_id="other-req"))
        collision = dict(self.request, request_id="other")
        with self.assertRaises(Refusal):
            self.send(collision, source("s"))
        self.assertEqual(self.ledger.status("job")["state"], "assigned")
        self.assertEqual(self.ledger.status("other")["state"], "created")
        with self.assertRaises(Hold):
            self.send(collision)
        for rid in ("job", "other"):
            self.assertEqual(self.ledger.status(rid)["hold_reason"], "message_conflict")
        with self.assertRaises(Refusal):
            self.start()
        self.assertEqual(self.launches, [])

    def test_launch_handoff_is_serialized_with_other_writers(self):
        self.assigned()

        def launch(dispatch):
            with closing(sqlite3.connect("store/thinkrelay.sqlite3", timeout=0)) as writer:
                with self.assertRaises(sqlite3.OperationalError) as blocked:
                    writer.execute("BEGIN IMMEDIATE")
                self.assertEqual(blocked.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            return self.launch(dispatch)

        self.ledger.start("d1", launch, cost=0)
        self.assertEqual(self.launches, ["d1"])

    def replace_after_start(self):
        self.assigned()
        self.start()
        self.project["members"]["s"]["generation"] = 3
        self.project["task"]["generation"] = 3
        self.ledger = self.open()
        self.assertEqual(self.ledger.recover(), ["d1"])

    def test_current_hub_confirms_failure_and_retries_after_handoff(self):
        self.replace_after_start()
        replacement = dict(self.dispatch, owner_generation=3, dispatch_id="d2", message_id="msg2")
        with self.assertRaises(Refusal):
            self.send(replacement)
        with self.assertRaises(Refusal):
            self.start()
        self.ledger.reconcile("d1", "failed", "confirmed-failure")
        self.ledger.retry(dict(replacement, attempt=2), **SAFETY)
        self.start("d2")
        self.assertEqual(self.task()["attempt"], 2)
        self.assertEqual(self.launches, ["d1", "d2"])

    def test_old_report_is_evidence_only_until_current_hub_confirms_it(self):
        self.request["payload"]["review_required"] = True
        self.replace_after_start()
        result = self.result()
        with self.assertRaises(Refusal):
            self.send(result, dict(source("s"), session="unknown"))
        self.assertIsNone(self.ledger.events("job")[-1]["evidence_ref"])
        with self.assertRaises(Refusal):
            self.send(result)
        event = self.ledger.events("job")[-1]
        self.assertEqual((event["action"], event["reason"], event["evidence_ref"]),
                         ("deny", "stale_sender", "finished"))
        self.assertEqual(self.task()["state"], "unknown")
        self.ledger.reconcile("d1", "running", "run-d1")
        with self.assertRaises(Refusal):
            self.ledger.reconcile("d1", "reported", "unrelated", result=result)
        self.ledger.reconcile("d1", "reported", "finished", result=result)
        review = self.reply("review", **REVISIONS, verdict="pass", evidence_ref="reviewed")
        self.send(dict(review, sender="r", reply_to="result"))
        self.assertTrue(self.ledger.verify("d1", **CHECKS, review_ref="reviewed")["complete"])
        self.assertEqual(self.launches, ["d1"])

    def test_resend_of_earlier_missing_artifact_cannot_undo_verification(self):
        self.assigned()
        self.start()
        missing = self.result(artifact=None)
        self.send(missing)
        self.send(dict(self.result(), message_id="supplement"))
        self.ledger.verify("d1", **CHECKS)
        self.assertTrue(self.send(dict(self.dispatch, message_id="copy"))["duplicate"])
        for key, parent in (("late", "msg1"), ("late2", "copy")):
            status = self.send(dict(missing, message_id=key, reply_to=parent))
            self.assertTrue(status["duplicate"])
            self.assertTrue(status["complete"])
        self.assertEqual([m["kind"] for m in self.ledger.outbox()], ["ack", "report"])

    def test_dispatch_id_conflict_blocks_start(self):
        self.assigned()
        changed = dict(self.dispatch["payload"], policy_ref="changed")
        with self.assertRaises(Refusal):
            self.send(dict(self.dispatch, payload=changed))
        with self.assertRaises(Refusal):
            self.start()
        self.assertEqual(self.launches, [])

    def test_invalid_request_and_source_do_not_create_work(self):
        for changes in (dict(project_id="B"), dict(recipient="s"), dict(reply_to="unknown"),
                        dict(schema_version=True), dict(schema_version=2), dict(extra=1),
                        dict(sent_at="invalid"), dict(payload=[])):
            with self.subTest(changes=changes), self.assertRaises(Refusal):
                self.send(dict(self.request, **changes))
        for sender in ({}, source("s"), dict(source("p"), session="unregistered"),
                       dict(source("p"), generation=2)):
            with self.subTest(sender=sender), self.assertRaises(Refusal):
                self.send(self.request, sender)
        self.assertEqual(self.ledger.outbox(), [])
        self.assertFalse(self.send(self.request)["duplicate"])

    def test_dispatch_requires_matching_request_owner_and_authority(self):
        self.send(self.request)
        for changes in (dict(reply_to="other"), dict(task_id="other"), dict(recipient="r"),
                        dict(owner_generation=1), dict(attempt=True), dict(attempt=2),
                        dict(payload=dict(self.dispatch["payload"], spec_ref="wrong"))):
            with self.subTest(changes=changes), self.assertRaises(Refusal):
                self.send(dict(self.dispatch, **changes))
        with self.assertRaises(Refusal):
            self.send(self.dispatch, source("s"))
        with self.assertRaises(Refusal):
            self.start()
        self.assertEqual(self.launches, [])
        self.assertFalse(self.send(self.dispatch)["duplicate"])

    def test_hub_only_and_no_reinitialization(self):
        self.assigned()
        with self.assertRaises(Hold):
            self.open(create=True)
        for sender in (source("s"), dict(source("h"), generation=2)):
            with self.subTest(sender=sender), self.assertRaises(Refusal):
                self.open(hub=sender).withdraw("job")
        self.assertFalse(self.ledger.status("job")["withdrawn"])
        self.assertEqual(self.task()["state"], "assigned")

    def test_new_hub_generation_invalidates_open_handle_with_stale_registry(self):
        self.assigned()
        self.registry = deepcopy(self.registry)
        self.registry["projects"]["A"]["members"]["h"].update(generation=2, session="A-new")
        current = self.open(hub=dict(source("h"), generation=2, session="A-new"))
        with self.assertRaises(Refusal):
            self.ledger.withdraw("job")
        self.assertFalse(current.status("job")["withdrawn"])
        current.withdraw("job")
        self.assertTrue(current.status("job")["withdrawn"])

    def test_start_requires_integer_zero_additional_cost(self):
        self.assigned()
        for cost in (1, -1, 0.0, False, None):
            with self.subTest(cost=cost), self.assertRaises(Refusal):
                self.start(cost=cost)
        self.assertEqual(self.launches, [])
        self.start()
        self.assertEqual(self.launches, ["d1"])

    def test_deadline_is_checked_at_start(self):
        self.assigned()
        self.now += timedelta(hours=1)
        with self.assertRaises(Refusal):
            self.start()
        self.assertEqual(self.task()["state"], "held")
        self.assertEqual(self.task()["hold_reason"], "expired")
        self.assertEqual(self.launches, [])

    def test_spoke_scope_is_rechecked_before_start(self):
        self.assigned()
        self.project["members"]["s"]["grants"].pop("edit")
        self.ledger = self.open()
        with self.assertRaises(Refusal):
            self.start()
        self.assertEqual(self.launches, [])

    def test_withdrawal_survives_reopen_and_redelivery(self):
        self.assigned()
        self.ledger.withdraw("job")
        self.ledger = self.open()
        self.assertTrue(self.send(self.request)["duplicate"])
        with self.assertRaises(Refusal):
            self.start()
        self.assertTrue(self.ledger.status("job")["withdrawn"])
        self.assertEqual(self.launches, [])

    def test_reassignment_fences_old_dispatch_and_old_replies(self):
        self.assigned()
        self.project["members"]["s"]["generation"] = 3
        self.project["task"]["generation"] = 3
        self.ledger = self.open()
        self.send(dict(self.dispatch, message_id="msg2", dispatch_id="d2", owner_generation=3))
        self.assertEqual(self.task()["attempt"], 1)
        with self.assertRaises(Refusal):
            self.start()
        with self.assertRaises(Refusal):
            self.send(self.reply("ack"))
        self.start("d2")
        self.assertEqual(self.launches, ["d2"])
        self.assertEqual(self.task()["owner_generation"], 3)

    def test_withdrawal_preserves_late_result_without_completing(self):
        self.assigned()
        self.start()
        self.ledger.withdraw("job")
        self.send(self.result())
        self.assertEqual(self.task()["artifact_ref"], "patch")
        self.assertTrue(self.ledger.status("job")["withdrawn"])
        self.assertFalse(self.ledger.status("job")["complete"])
        with self.assertRaises(Refusal):
            self.start()
        self.assertEqual(self.launches, ["d1"])

    def test_ack_is_not_start_evidence_and_replies_must_correspond(self):
        self.assigned()
        self.send(self.reply("ack"))
        self.assertEqual(self.task()["state"], "assigned")
        self.start()
        result = self.result()
        for changes in (dict(reply_to="missing"), dict(attempt=2), dict(owner_generation=1),
                        dict(payload=dict(result["payload"], target_sha="c" * 40)),
                        dict(payload=dict(result["payload"], run_id="other"))):
            with self.subTest(changes=changes), self.assertRaises(Refusal):
                self.send(dict(result, **changes))
        self.assertEqual(self.task()["state"], "running")
        self.send(result)
        self.assertEqual(self.task()["state"], "reported")

    def test_unknown_blocks_restart_and_retry_but_not_independent_work(self):
        self.request["payload"]["task_ids"].append("other")
        self.assigned()
        self.send(dict(self.dispatch, task_id="other", message_id="msg2", dispatch_id="d2"))

        def lost_response(message):
            self.launch(message)
            raise TimeoutError

        with self.assertRaises(Hold):
            self.ledger.start("d1", lost_response, cost=0)
        self.ledger = self.open()
        self.assertEqual(self.task()["state"], "unknown")
        with self.assertRaises(Refusal):
            self.start()
        with self.assertRaises(Refusal):
            self.ledger.retry(dict(self.dispatch, dispatch_id="d3", message_id="msg3",
                                   attempt=2), **SAFETY)
        self.start("d2")
        self.ledger.reconcile("d1", "running", "run-d1")
        self.send(self.result())
        self.assertEqual(self.launches, ["d1", "d2"])
        self.assertFalse(self.ledger.verify("d1", **CHECKS)["complete"])

    def test_missing_run_id_is_not_evidence_of_failure(self):
        self.assigned()

        def missing_id(message):
            self.launch(message)
            return None

        with self.assertRaises(Hold):
            self.ledger.start("d1", missing_id, cost=0)
        self.assertEqual(self.task()["state"], "unknown")
        with self.assertRaises(Refusal):
            self.ledger.reconcile("d1", "failed", None)
        with self.assertRaises(Refusal):
            self.start()
        self.assertEqual(self.launches, ["d1"])

    def test_dependency_requires_verification(self):
        self.request["payload"]["task_ids"].append("other")
        self.assigned()
        self.send(dict(self.dispatch, task_id="other", message_id="msg2", dispatch_id="d2",
                       payload=dict(self.dispatch["payload"], depends_on=["build"])))
        self.start()
        self.send(self.result())
        with self.assertRaises(Refusal):
            self.start("d2")
        self.assertEqual(self.launches, ["d1"])
        self.ledger.verify("d1", **CHECKS)
        self.start("d2")
        self.assertEqual(self.launches, ["d1", "d2"])

    def test_retries_require_failed_evidence_all_safety_checks_and_new_id(self):
        self.assigned()
        self.start()
        self.ledger.reconcile("d1", "failed", "failure")
        retry = dict(self.dispatch, message_id="retry", dispatch_id="d2", attempt=2)
        for key in ("stopped", "side_effects_checked", "authorized", "safe"):
            with self.subTest(key=key), self.assertRaises(Refusal):
                self.ledger.retry(retry, **{**SAFETY, key: False})
        with self.assertRaises(Refusal):
            self.ledger.retry(dict(retry, dispatch_id="d1"), **SAFETY)
        with self.assertRaises(Refusal):
            self.send(retry)
        self.assertEqual(self.task()["attempt"], 1)
        self.assertEqual(self.launches, ["d1"])

    def test_two_retries_exhaust_budget(self):
        self.assigned()
        for attempt in range(1, 4):
            current = f"d{attempt}"
            self.start(current)
            self.ledger.reconcile(current, "failed", f"failed-{attempt}")
            retry = dict(self.dispatch, attempt=attempt + 1, dispatch_id=f"d{attempt+1}",
                         message_id=f"msg{attempt+1}")
            if attempt < 3:
                self.ledger.retry(retry, **SAFETY)
            else:
                with self.assertRaises(Refusal):
                    self.ledger.retry(retry, **SAFETY)
        self.assertEqual(self.launches, ["d1", "d2", "d3"])
        self.assertEqual(self.task()["attempt"], 3)

    def test_supplement_with_changed_evidence_holds_request(self):
        self.assigned()
        self.start()
        self.send(self.result(artifact=None))
        changed = dict(self.result(), message_id="changed")
        changed["payload"]["evidence_ref"] = "different"
        with self.assertRaises(Hold):
            self.send(changed)
        self.assertIsNone(self.task()["artifact_ref"])
        self.assertEqual(self.ledger.status("job")["hold_reason"], "result_conflict")

    def test_missing_artifact_and_review_prevent_premature_completion(self):
        self.request["payload"]["review_required"] = True
        self.assigned()
        self.start()
        self.send(self.result(artifact=None))
        self.assertEqual(self.task()["state"], "reported")
        with self.assertRaises(Refusal):
            self.ledger.verify("d1", **CHECKS)
        self.assertFalse(self.ledger.status("job")["complete"])
        self.send(dict(self.result(), message_id="supplement"))
        with self.assertRaises(Refusal):
            self.ledger.verify("d1", **CHECKS)
        review = self.reply("review", **REVISIONS, verdict="pass", evidence_ref="reviewed")
        review.update(sender="r", reply_to="supplement")
        with self.assertRaises(Refusal):
            self.send(review, source("s"))
        self.send(review)
        for changes in (dict(artifact_ref="other"), dict(target_sha="c" * 40),
                        dict(tests_ref=None), dict(review_ref="unknown")):
            with self.subTest(changes=changes), self.assertRaises(Refusal):
                self.ledger.verify("d1", **{**CHECKS, "review_ref": "reviewed", **changes})
        status = self.ledger.verify("d1", **CHECKS, review_ref="reviewed")
        self.assertTrue(status["complete"])
        self.assertEqual(self.task()["state"], "verified")

    def test_negative_review_cannot_be_used_as_approval(self):
        self.request["payload"]["review_required"] = True
        self.assigned()
        self.start()
        self.send(self.result())
        review = self.reply("review", **REVISIONS, verdict="reject", evidence_ref="rejected")
        self.send(dict(review, sender="r", reply_to="result"))
        with self.assertRaises(Refusal):
            self.ledger.verify("d1", **CHECKS, review_ref="rejected")
        self.assertFalse(self.ledger.status("job")["complete"])
        self.assertNotIn("report", [m["kind"] for m in self.ledger.outbox()])

    def test_outbox_survives_reopen_without_recreating_sent_messages(self):
        self.assigned()
        self.start()
        self.send(self.result())
        self.ledger.verify("d1", **CHECKS)
        pending = self.ledger.outbox()
        self.assertTrue({"ack", "report"} <= {message["kind"] for message in pending})
        self.assertEqual(sum(message["kind"] == "report" for message in pending), 1)
        self.ledger = self.open()
        self.assertEqual(self.ledger.outbox(), pending)
        for message in pending:
            self.ledger.mark_sent(message["message_id"])
        self.assertTrue(self.send(self.result())["duplicate"])
        self.send(self.reply("progress", evidence_ref="late"))
        self.assertTrue(self.ledger.status("job")["complete"])
        self.assertEqual(self.open().outbox(), [])
