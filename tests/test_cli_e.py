"""A separate client must distinguish an empty result from an unavailable ledger."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import sqlite3
import unittest

import test_cli_b


class ProgressCommands(unittest.TestCase):
    setUp = test_cli_b.LedgerCommands.setUp
    command = test_cli_b.LedgerCommands.command
    receive = test_cli_b.LedgerCommands.receive

    def progress(self, **options):
        return self.command("progress", "--request-id", "demo-1", **options)

    def test_progress_requires_hub_and_request(self):
        self.command("init")
        self.progress(source="spoke", expected=1)
        self.command("progress", expected=2)
        self.command("progress", "--request-id", "demo-1", "--request-id", "demo-1", expected=2)
        self.assertEqual(list((self.root / "B/store").iterdir()), [])

    def test_unavailable_ledger_is_not_zero_outstanding(self):
        self.assertNotIn("uncollected", self.progress(expected=2))
        self.command("init")
        self.receive("partner", "request")
        self.receive("hub", "dispatch")
        with closing(sqlite3.connect(self.root / "A/store/thinkrelay.sqlite3")) as db:
            db.execute("PRAGMA user_version = 999")
        self.assertNotIn("uncollected", self.progress(expected=2))

    def test_received_twice_has_one_progress_record(self):
        self.command("init")
        self.receive("partner", "request")
        self.receive("hub", "dispatch")
        self.assertTrue(self.receive("hub", "dispatch")["duplicate"])
        progress = self.progress()
        self.assertEqual(progress["request_id"], "demo-1")
        self.assertEqual(progress["uncollected"], ["aggregate"])
        task, = progress["tasks"]
        self.assertEqual(task["state"], "assigned")
        self.assertIsNone(task["ack_at"])
        self.assertFalse(progress["complete"])
        self.assertEqual(self.progress()["tasks"][0]["first_sent_at"], task["first_sent_at"])

    def test_overdue_on_first_poll_by_successor(self):
        self.command("init")
        sent = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=12)
        stamp = sent.strftime("%Y-%m-%dT%H:%M:%SZ")
        for origin, name in [("partner", "request"), ("hub", "dispatch")]:
            path = self.root / (name + ".json")
            data = json.loads(path.read_text())
            path.write_text(json.dumps(dict(data, sent_at=stamp)))
            self.receive(origin, name)
        registry = json.loads((self.root / "registry.json").read_text())
        members = registry["projects"]["A"]["members"]
        members["next"] = dict(members.pop("h"), session="A-next", generation=2)
        hub = json.loads((self.root / "hub.json").read_text())
        successor = dict(hub, member_id="next", session="A-next", generation=2)
        (self.root / "updated.json").write_text(json.dumps(registry))
        (self.root / "next.json").write_text(json.dumps(successor))
        for _ in range(2):
            result = self.progress(source="next", registry="updated")
            task, = result["tasks"]
            self.assertTrue(task["investigating"] and task["escalated"])
            self.assertEqual(task["state"], "assigned")
            self.assertEqual(task["first_sent_at"], stamp)
            self.assertEqual(datetime.fromisoformat(task["reconcile_started_at"]),
                             sent + timedelta(seconds=60))
            self.assertEqual(result["exceptions"][0]["decision_to"], "thinking_partner")
        self.progress(expected=1)
