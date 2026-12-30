"""Run two independent installations with colliding local request/message IDs."""

from contextlib import chdir
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from thinkrelay import Ledger
from thinkrelay.doctor import diagnose
from thinkrelay.validation import Refusal


def snapshot(root):
    return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in [root, *root.rglob("*")]}


class Deployment(unittest.TestCase):
    def test_isolated_restart(self):
        with tempfile.TemporaryDirectory() as scratch:
            base = Path(scratch).resolve() / "fixtures"
            script = Path(__file__).resolve().parents[1] / "examples/prepare_demo.py"
            subprocess.run([sys.executable, "-IBS", str(script), str(base)], check=True, timeout=20)

            def load(name):
                return json.loads((base / (name + ".json")).read_bytes())

            registry = load("registry")
            request = load("request")
            projects = [
                dict(id=k.lower(), root=p["root"], store=p["store"], inbox=p["inbox"],
                     watch=p["root"], notify="route-" + k.lower())
                for k, p in registry["projects"].items()
            ]
            inventory = dict(schema_version=1, projects=projects, inventory_complete=True)
            for key in ("A", "B"):
                with chdir(base / key):
                    hub = dict(load("hub"), project_id=key, session=key + "-h")
                    partner = dict(load("partner"), project_id=key, session=key + "-p")
                    ledger = Ledger(registry, hub, create=True)
                    receipt = ledger.receive(dict(request, project_id=key), partner)
                    self.assertFalse(receipt["duplicate"])

            before = snapshot(base)
            for key in ("A", "B"):
                data = dict(inventory, target=key.lower(), hooks=[])
                self.assertEqual(diagnose(data)["status"], "clear")
                other = "B" if key == "A" else "A"
                data["hooks"].append(dict(scope="global", guard="after", destination=other.lower()))
                self.assertEqual(diagnose(data)["reasons"], ["foreign_destination", "unsafe_guard"])
            self.assertEqual(snapshot(base), before)

            for key, other in (("A", "B"), ("B", "A")):
                other_before = snapshot(base / other)
                with chdir(base / key):
                    hub = dict(load("hub"), project_id=key, session=key + "-h")
                    partner = dict(load("partner"), project_id=key, session=key + "-p")
                    ledger = Ledger(registry, hub)
                    self.assertTrue(ledger.receive(dict(request, project_id=key), partner)["duplicate"])
                    with self.assertRaises(Refusal):
                        ledger.receive(dict(request, project_id=other), partner)
                    again = Ledger(registry, hub)
                    self.assertEqual(len(again.status(request["request_id"])["tasks"]), 1)
                    self.assertEqual([msg["project_id"] for msg in again.outbox()], [key])
                self.assertEqual(snapshot(base / other), other_before)
