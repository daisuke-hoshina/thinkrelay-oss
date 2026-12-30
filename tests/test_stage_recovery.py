"""Separate receipt-only exception for a live v1 conversation. No model calls."""

from contextlib import chdir
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import time
from unittest.mock import patch

import test_stage
from thinkrelay import stage, stage_recovery as recovery
from thinkrelay.validation import Hold


class ReturnOnly(test_stage.Fixture):
    slots = ["implementation", "test"]

    def hold(self):
        self.ready()
        for slot in self.slots:
            self.action("assign", slot=slot)
            self.action("started", slot=slot, task="task-" + slot)
        self.action("block", reason="unknown")
        self.payload = dict(request_id=self.rid, returns={
            slot: dict(task="task-" + slot, files=files)
            for slot, files in [("implementation", test_stage.IMPL), ("test", test_stage.TEST)]})

    def proposal(self):
        # Fixture.issue also calls this method before the original stage starts.
        if not hasattr(self, "payload"):
            return super().proposal()
        return recovery.propose(self.root, self.tp, self.rid, self.slots, expires_at=int(time.time()) + 600)

    def prepare_return(self, **changes):
        options = dict(approved=self.proposal(), decision_id="separate", workers_ended=True, normal_only=True)
        result = recovery.prepare(self.root, self.tp, self.rid, self.slots, **(options | changes))
        self.path = Path(result["receiver"])
        with recovery.journal(self.path.parent / "store") as store:
            self.pin = recovery.digest(recovery.encode(store.events[0]["grant"]))

    def deliver(self, payload=None, room="fixture"):
        with chdir(self.folder):
            return recovery.receive(self.root, "sample", self.invite, room, self.rid, self.pin,
                                    StringIO(json.dumps(payload or self.payload)))

    def test_expired_original_separate_consent_no_reopen(self):
        self.hold()
        with patch("time.time", return_value=self.scope["expires_at"] + 5):
            before = self.action("status")
            self.assertTrue(before["expired"])
            self.prepare_return()
            self.assertEqual(recovery.inspect(self.root, self.tp, self.rid)["status"], "waiting")
            result = self.deliver()
            self.assertEqual(result["status"], "unverified_saved")
            self.assertFalse(result["execution_authorized"])
            self.assertNotIn("def twice", str(result))
            with self.assertRaisesRegex(Hold, "already_received"):
                self.deliver()
            with self.assertRaisesRegex(Hold, "recovery_exists"):
                self.prepare_return()
            read = recovery.inspect(self.root, self.tp, self.rid, collect=True)
            self.assertEqual(read["files"], {"implementation": test_stage.IMPL, "test": test_stage.TEST})
            self.assertEqual(read["digest"], result["digest"])
            status = recovery.inspect(self.root, self.tp, self.rid)
            self.assertNotIn("files", status)
            self.assertEqual(status["status"], "collected_unverified")
            self.assertEqual(self.action("status"), before)
            with self.assertRaisesRegex(Hold, "stage_blocked"):
                self.action("build")
            self.assertFalse(list((self.root / ".thinkrelay/artifacts").iterdir()))

    def test_approval_and_identity(self):
        self.hold()
        for options, reason in [({"decision_id": "one"}, "decision_used"),
                                ({"workers_ended": None}, "recovery_unverified"),
                                ({"normal_only": False}, "recovery_unverified"),
                                ({"approved": dict(self.proposal(), execution_authorized=True)}, "decision_mismatch")]:
            with self.assertRaisesRegex(Hold, reason):
                self.prepare_return(**options)
        self.prepare_return()
        with self.assertRaisesRegex(Hold, "different_hub_session"):
            self.deliver(room="other")
        with self.assertRaisesRegex(Hold, "wrong_role"):
            recovery.inspect(self.root, self.bound, self.rid, collect=True)
        with self.assertRaisesRegex(Hold, "request_mismatch"):
            self.deliver(dict(self.payload, request_id="other"))
        with self.assertRaisesRegex(Hold, "reply_not_received"):
            recovery.inspect(self.root, self.tp, self.rid, collect=True)

    def test_reject_wrong_files_task_raw_log_and_partial_batch(self):
        self.hold()
        self.prepare_return()
        for change in (dict(files={"../bad": "x"}), dict(files={"other": "bad"}),
                       dict(task="task-test"), dict(log="private")):
            altered = deepcopy(self.payload)
            altered["returns"]["implementation"].update(change)
            with self.assertRaises(Hold):
                self.deliver(altered)
        with self.assertRaises(Hold):
            self.deliver(dict(self.payload, returns={}))
        self.assertEqual(recovery.inspect(self.root, self.tp, self.rid)["status"], "waiting")

    def test_recovery_expiry_and_withdrawal(self):
        self.hold()
        self.prepare_return()
        with patch("time.time", return_value=time.time() + 700), self.assertRaisesRegex(Hold, "recovery_expired"):
            self.deliver()
        stage.partner_command(self.root, self.tp, "stage-stop", self.rid)
        with self.assertRaisesRegex(Hold, "recovery_unavailable"):
            self.deliver()

    def test_separate_withdrawal(self):
        self.hold()
        self.prepare_return()
        recovery.withdraw(self.root, self.tp, self.rid)
        self.assertEqual(recovery.inspect(self.root, self.tp, self.rid)["status"], "withdrawn")
        with self.assertRaisesRegex(Hold, "recovery_withdrawn"):
            self.deliver()
        self.assertEqual(self.action("status")["hold"], "unknown")

    def test_receiver_tampering(self):
        self.hold()
        self.prepare_return()
        self.path.write_text("replaced")
        with self.assertRaisesRegex(Hold, "receiver_changed"):
            self.deliver()
