"""Exercise Connect's local handoff with synthetic identities and an existing ledger."""

import json
from pathlib import Path
import unittest

import test_ledger
from thinkrelay.handoff import deliver_once
from thinkrelay.messages import encode
from thinkrelay.validation import Refusal


class ConnectHandoff(unittest.TestCase):
    def setUp(self):
        self.case = test_ledger.LedgerTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.send(self.case.request)
        self.inbox = Path(self.case.project["inbox"])

    def publish(self, **changes):
        dispatch = dict(self.case.dispatch, **changes)
        accepted = self.case.send(dispatch)
        if accepted["duplicate"]:
            return False
        member = self.case.project["members"][dispatch["recipient"]]
        packet = dict(session=member["session"], dispatch=dispatch)
        return deliver_once(self.inbox, dispatch["dispatch_id"], encode(packet).encode())

    def test_received_collected_verified_and_reopened(self):
        self.assertTrue(self.publish())
        packet = json.loads((self.inbox / "d1.json").read_bytes())
        spoke = test_ledger.source("s")
        self.assertEqual(packet, dict(session=spoke["session"], dispatch=self.case.dispatch))
        task, = self.case.ledger.progress("job")["tasks"]
        self.assertIsNone(task["ack_at"])
        self.assertFalse(task["collected"])
        self.case.ledger = self.case.open()
        self.assertFalse(self.publish())
        ack = self.case.reply("ack")
        self.assertFalse(self.case.send(ack, spoke)["duplicate"])
        self.assertTrue(self.case.send(ack, spoke)["duplicate"])
        task, = self.case.ledger.progress("job")["tasks"]
        self.assertIsNotNone(task["ack_at"])
        self.assertEqual(task["state"], "assigned")
        # The existing session's acceptance is simulated by a local callback.
        self.case.start()
        result = self.case.result()
        self.assertFalse(self.case.send(result, spoke)["complete"])
        self.case.ledger = self.case.open()
        self.assertTrue(self.case.send(result, spoke)["duplicate"])
        self.assertTrue(self.case.ledger.progress("job")["tasks"][0]["collected"])
        self.assertTrue(self.case.ledger.verify("d1", **test_ledger.CHECKS)["complete"])
        self.assertEqual(self.case.launches, ["d1"])
        self.assertEqual([m["kind"] for m in self.case.ledger.outbox()].count("report"), 1)

    def test_wrong_route_and_stale_receiver(self):
        for change in (dict(project_id="B"), dict(recipient="r"), dict(owner_generation=1)):
            with self.subTest(change=change), self.assertRaises(Refusal):
                self.publish(**change)
        self.assertEqual(list(self.inbox.iterdir()), [])
        self.assertTrue(self.publish())
        for change in (dict(session="foreign"), dict(project_id="B"), dict(generation=1)):
            with self.subTest(change=change), self.assertRaises(Refusal):
                self.case.send(self.case.reply("ack"), dict(test_ledger.source("s"), **change))
        self.assertIsNone(self.case.ledger.progress("job")["tasks"][0]["ack_at"])

    def test_withdrawn_after_publication_does_not_start(self):
        self.assertTrue(self.publish())
        self.case.ledger.withdraw("job")
        self.case.ledger = self.case.open()
        with self.assertRaises(Refusal):
            self.case.start()
        self.assertEqual(self.case.launches, [])
        self.assertFalse(self.case.ledger.status("job")["complete"])

    def test_restart_between_recording_and_publication_does_not_guess_delivery(self):
        self.case.send(self.case.dispatch)
        self.case.ledger = self.case.open()
        self.assertFalse(self.publish())
        self.assertEqual(list(self.inbox.iterdir()), [])
        progress = self.case.ledger.progress("job")
        self.assertEqual(progress["uncollected"], ["build"])
        self.assertIsNone(progress["tasks"][0]["ack_at"])
