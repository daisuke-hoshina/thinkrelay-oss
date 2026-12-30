"""Two consenting local clients. No CLI account, model or external session."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import test_adapter
from thinkrelay import connect, mailbox
from thinkrelay.validation import Hold


class Mailbox(test_adapter.Prepared):
    def setUp(self):
        super().setUp()
        self.tp = self.register("thinking_partner")
        self.hub = self.register("hub")
        self.db = self.root / ".thinkrelay/inbox/mailbox.sqlite3"
        self.post = dict(request_id="job", text="文字列を逆順にしてください。\nOrbit")

    def register(self, role):
        proof = dict(project_id="sample", role=role, session_id="fixture-" + role,
                     key=secrets.token_hex(32))
        plan = dict(proof, expires_at=int(time.time()) + 300)
        preview = connect.execute(self.root, "plan", plan)
        self.assertEqual(preview["scope"], "notice_ids_only")
        record = connect.execute(self.root, "register", dict(plan, approval=preview["approval"]))
        return dict(proof, registration_id=record["registration_id"])

    def bind(self):
        for user in (self.tp, self.hub):
            plan = self.call("plan", user)
            self.assertEqual(plan["scope"], "local_text_only")
            user["pair_id"] = plan["pair_id"]
            self.call("join", user)
        self.assertEqual(self.tp["pair_id"], self.hub["pair_id"])

    def call(self, action, actor, **kwargs):
        value = mailbox.execute(self.root, action, dict(actor, **kwargs))
        self.assertFalse(value["launch_authorized"] or value["external_identity_verified"])
        self.assertNotIn(actor["key"], json.dumps(value))
        return value

    def receive(self, actor, rid="job"):
        envelope = self.call("take", actor, request_id=rid)
        proof = dict(request_id=rid, receipt=envelope["receipt"])
        self.assertFalse(self.call("ack", actor, **proof)["duplicate"])
        self.assertTrue(self.call("ack", actor, **proof)["duplicate"])
        return envelope

    def test_pair_requires_opt_in_on_both_sides(self):
        pair = self.call("plan", self.tp)["pair_id"]
        self.assertFalse(self.db.exists())
        self.tp["pair_id"] = pair
        with self.assertRaisesRegex(Hold, "pair_not_joined"):
            self.call("request", self.tp, **self.post)
        self.assertEqual(self.call("join", self.tp)["status"], "waiting_for_peer")
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(Hold, "pair_not_joined"):
            self.call("request", self.tp, **self.post)
        self.assertEqual(self.call("join", self.hub, pair_id=pair)["status"], "paired")
        self.assertEqual(self.call("join", self.tp)["status"], "paired")
        for user in (self.tp, self.hub):
            self.assertNotIn(user["key"].encode(), self.db.read_bytes())

    def test_install_before_hub_binds_storage_only(self):
        with self.assertRaisesRegex(Hold, "wrong_role"):
            self.call("init", self.hub)
        self.revoke(self.hub)
        with self.assertRaises(Hold):
            self.call("init", self.tp, key="a" * 64)
        self.assertFalse(self.db.exists())
        installed = self.call("init", self.tp)
        self.assertEqual(installed["scope"], "storage_only")
        self.assertEqual(installed["status"], "initialized")
        self.assertEqual(installed["hub_registration"], "unregistered")
        self.assertEqual(installed["entries"], 0)
        self.assertEqual(self.call("init", self.tp)["status"], "ready")
        with self.assertRaisesRegex(Hold, "peer_unavailable"):
            self.call("plan", self.tp)
        self.hub = self.register("hub")
        pair = self.call("plan", self.tp)["pair_id"]
        with self.assertRaisesRegex(Hold, "pair_not_joined"):
            self.call("request", self.tp, pair_id=pair, **self.post)
        self.bind()
        self.call("request", self.tp, **self.post)
        self.assertEqual(self.receive(self.hub)["text"], self.post["text"])
        self.db.rename(self.root / "original")
        with self.assertRaises(Hold):
            self.call("init", {k: v for k,v in self.tp.items() if k != "pair_id"})
        self.assertFalse(self.db.exists())

    def test_distinct_clients_using_cli_only(self):
        script = Path(__file__).resolve().parents[1] / "examples/mailbox_demo.py"
        result = subprocess.run([sys.executable, "-IBS", str(script)], cwd=self.root, env=self.env,
                                capture_output=True, text=True, timeout=65, check=True)
        self.assertEqual(json.loads(result.stdout), dict(
            synthetic=True, request="received", reply="collected", duplicate_suppressed=True,
            hub_stop="received_by_tp", late_reply="held", external_sessions=0, model_calls=0))
        self.assertEqual(result.stderr, "")
        self.assertFalse(self.db.exists())

    def test_first_listener_can_wait_for_peer_before_it_joins(self):
        pair = self.call("plan", self.hub)["pair_id"]
        self.hub["pair_id"] = self.tp["pair_id"] = pair
        self.assertEqual(self.call("join", self.hub)["status"], "waiting_for_peer")
        with self.assertRaisesRegex(Hold, "pair_not_joined"):
            self.call("wait", self.tp, seconds=1)
        ready = threading.Event()
        original = mailbox._once

        def listen(*args):
            value = original(*args)
            if value["status"] == "waiting_for_peer":
                ready.set()
            return value
        with patch.object(mailbox, "_once", side_effect=listen), ThreadPoolExecutor(1) as pool:
            listener = pool.submit(self.call, "wait", self.hub, seconds=5)
            self.assertTrue(ready.wait(3))
            self.assertEqual(self.call("join", self.tp)["status"], "paired")
            self.call("request", self.tp, **self.post)
            self.assertEqual(listener.result(timeout=6)["pending"], ["job"])

    def test_round_trip_is_idempotent_and_status_is_private(self):
        self.bind()
        self.assertFalse(self.call("request", self.tp, **self.post)["duplicate"])
        self.assertTrue(self.call("request", self.tp, **self.post)["duplicate"])
        state = self.call("wait", self.hub, seconds=1)
        self.assertEqual(state["pending"], ["job"])
        self.assertNotIn("Orbit", json.dumps(state))
        self.assertEqual(self.call("status", self.tp)["pending"], [])
        with self.assertRaisesRegex(Hold, "message_conflict"):
            self.call("request", self.tp, request_id="job", text="changed")
        with self.assertRaisesRegex(Hold, "reply_not_expected"):
            self.call("reply", self.hub, request_id="job", text="early")
        self.assertEqual(self.receive(self.hub)["text"], self.post["text"])
        with self.assertRaisesRegex(Hold, "nothing_pending"):
            self.call("take", self.hub, request_id="job")
        answer = dict(request_id="job", text="tibrO")
        self.assertFalse(self.call("reply", self.hub, **answer)["duplicate"])
        self.assertTrue(self.call("reply", self.hub, **answer)["duplicate"])
        self.assertEqual(self.receive(self.tp)["text"], "tibrO")
        self.assertEqual(self.call("request", self.tp, **self.post)["status"], "collected")
        with self.assertRaisesRegex(Hold, "nothing_pending"):
            self.call("take", self.tp, request_id="job")
        self.assertFalse(self.call("status", self.hub)["pending"])
        self.assertNotIn(b"Orbit", (self.root / ".thinkrelay/sessions/connect.json").read_bytes())

    def test_stop_at_either_end_blocks_late_work(self):
        self.bind()
        for who, peer, stage in ((self.tp, self.hub, "pending"), (self.hub, self.tp, "received"),
                                 (self.hub, self.tp, "answered")):
            self.call("request", self.tp, request_id=stage, text="data")
            if stage != "pending":
                self.receive(self.hub, stage)
            if stage == "answered":
                self.call("reply", self.hub, request_id=stage, text="answer")
            self.assertEqual(self.call("stop", who, request_id=stage)["status"], "stop_requested")
            self.assertTrue(self.call("stop", who, request_id=stage)["duplicate"])
            self.assertEqual(self.call("status", peer)["pending"], [stage])
            notice = self.receive(peer, stage)
            self.assertEqual(notice["kind"], "stop")
            self.assertNotIn("text", notice)
            with self.assertRaises(Hold):
                self.call("reply", self.hub, request_id=stage, text="late")
            self.assertEqual(self.call("status", who)["requests"][stage]["state"], "stop_received")

    def test_one_claim_even_with_concurrent_receivers(self):
        self.bind()
        self.call("request", self.tp, **self.post)

        def take(_):
            try:
                return self.call("take", self.hub, request_id="job")["text"]
            except Hold as e:
                self.assertEqual(e.args[0], "nothing_pending")
                return None
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(take, range(4))).count(self.post["text"]), 1)

    def test_lost_receipt_is_not_collection_or_a_new_delivery(self):
        self.bind()
        self.call("request", self.tp, **self.post)
        self.receive(self.hub)
        self.call("reply", self.hub, request_id="job", text="unconfirmed")
        item = self.call("take", self.tp, request_id="job")
        proof = item["receipt"]
        self.assertNotIn(proof.encode(), self.db.read_bytes())
        for side in (self.hub, self.tp):
            report = self.call("status", side)
            self.assertEqual(report["unconfirmed"], ["job"])
            self.assertEqual(report["pending"], [])
            self.assertNotIn(proof, json.dumps(report))
            with self.assertRaises(Hold):
                self.call("take", side, request_id="job")
        for side, token in ((self.hub, proof), (self.tp, "0" * 64)):
            with self.assertRaisesRegex(Hold, "invalid_receipt"):
                self.call("ack", side, request_id="job", receipt=token)
        self.call("stop", self.hub, request_id="job")
        with self.assertRaisesRegex(Hold, "receipt_superseded"):
            self.call("ack", self.tp, request_id="job", receipt=proof)
        self.assertEqual(self.receive(self.tp)["kind"], "stop")

    def test_credentials_and_role_are_bound(self):
        self.bind()
        for bad in (dict(role="implementation"), dict(key="a" * 64), dict(project_id="other"),
                    dict(session_id="unknown"), dict(pair_id="b" * 64), dict(registration_id="x")):
            with self.assertRaises(Hold):
                self.call("status", self.hub, **bad)
        for bad in ("", " ", "\x00", "\x1b[31m", "\ud800", "星" * 2731):
            with self.assertRaises(Hold):
                self.call("request", self.tp, request_id="job", text=bad)
        with self.assertRaises(Hold):
            self.call("request", self.hub, **self.post)
        with self.assertRaises(Hold):
            self.call("reply", self.tp, **self.post)
        self.assertEqual(self.call("status", self.tp)["requests"], {})

    def revoke(self, actor):
        target = {k: actor[k] for k in ("project_id", "role", "registration_id")}
        connect.execute(self.root, "revoke", target)

    def test_replacement_cannot_take_old_messages(self):
        self.bind()
        self.call("request", self.tp, **self.post)
        self.revoke(self.hub)
        with self.assertRaises(Hold):
            self.call("status", self.tp)
        self.hub = self.register("hub")
        with self.assertRaisesRegex(Hold, "pair_changed"):
            self.call("status", self.tp)
        self.tp.pop("pair_id")
        self.bind()
        self.assertFalse(self.call("status", self.hub)["pending"])
        with self.assertRaisesRegex(Hold, "request_conflict"):
            self.call("request", self.tp, **self.post)

    def test_recheck_expiry_and_stop(self):
        self.bind()
        self.call("request", self.tp, **self.post)
        with patch.object(connect.time, "time", return_value=time.time() + 301):
            with self.assertRaises(Hold):
                self.call("take", self.hub, request_id="job")
        (self.root / ".thinkrelay/state/STOP").touch()
        with self.assertRaises(Hold):
            self.call("take", self.hub, request_id="job")

    def test_missing_database_or_link_does_not_reset_claims(self):
        self.bind()
        self.call("request", self.tp, **self.post)
        saved = self.root / "preserved"
        self.db.rename(saved)
        with self.assertRaises(Hold):
            self.call("join", self.hub)
        self.assertFalse(self.db.exists())
        self.db.symlink_to(saved)
        with self.assertRaises(Hold):
            self.call("take", self.hub, request_id="job")

    def test_input_change_during_take_rolls_back_claim(self):
        self.bind()
        self.call("request", self.tp, **self.post)
        original = mailbox._operate
        marker = self.root / ".thinkrelay/state/STOP"

        def interrupted(*args, **kwargs):
            result = original(*args, **kwargs)
            marker.touch()
            return result
        with patch.object(mailbox, "_operate", side_effect=interrupted):
            with self.assertRaisesRegex(Hold, "project_changed"):
                self.call("take", self.hub, request_id="job")
        os.rename(marker, self.root / "fixture-stop")
        self.assertEqual(self.call("take", self.hub, request_id="job")["text"], self.post["text"])
