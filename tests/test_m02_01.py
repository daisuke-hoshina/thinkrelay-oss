"""M02-01 acceptance tests. All projects, sessions and startup settings are synthetic."""

import io
import json
import os
import stat
import sys
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from thinkrelay import check
from thinkrelay.cli import main


ROLES = {
    "h": ("hub", 1, {"update": "store", "assign": "store"}),
    "s": ("spoke", 2, {"submit": "inbox", "edit": "src"}),
    "p": ("thinking_partner", 1, {"read_report": "inbox"}),
    "r": ("reviewer", 1, {"inspect": "src", "review": "inbox"}),
}
REVISION = {"base_sha": "a" * 40, "target_sha": "b" * 40}


def project(root):
    for name in ("store", "inbox", "src", "src/lib"):
        directory = root / name
        directory.mkdir(parents=True)
        (directory / "marker").write_text(f"{root.name}/{name}", encoding="utf-8")
    members = {
        key: dict(role=role, generation=generation, grants=grants.copy(),
                  product="codex", session=f"{root.name}-{key}")
        for key, (role, generation, grants) in ROLES.items()
    }
    return {
        "root": str(root), "store": str(root / "store"), "inbox": str(root / "inbox"),
        "members": members,
        "task": dict(owner="s", generation=2, implementers=[f"{root.name}-s"], **REVISION),
        "startup": {"complete": True, "hooks": []},
    }


def messages(member="h", operation="update", target="store", *, project_id="A"):
    role, generation, _ = ROLES[member]
    source = dict(schema_version=1, project_id=project_id, member_id=member,
                  session=f"{project_id}-{member}", generation=generation)
    request = dict(schema_version=1, project_id=project_id, role=role,
                   operation=operation, target=target, owner_generation=2)
    if operation in ("inspect", "review"):
        request.update(REVISION)
    return source, request


def snapshot(root):
    tree = {}
    for path in root.rglob("*"):
        info = path.lstat()
        content = None
        if stat.S_ISLNK(info.st_mode):
            content = os.readlink(path)
        elif stat.S_ISREG(info.st_mode):
            content = path.read_bytes()
        tree[path.relative_to(root)] = (info.st_mode, info.st_ino, info.st_nlink, content)
    return tree


# CPython audit hooks cannot be removed. Observe only the synchronous checks.
_events = None
_forbidden = {
    "os.system", "os.exec", "os.fork", "os.forkpty", "os.posix_spawn", "os.spawn",
    "subprocess.Popen", "socket.connect", "os.link", "os.symlink", "os.mkdir",
    "os.remove", "os.rmdir", "os.rename", "os.chmod", "os.chown", "os.truncate",
    "os.utime", "os.setxattr", "os.removexattr", "os.chdir",
}


def observe(event, args):
    if _events is None:
        return
    write = event == "open" and args[2] & (
        os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    )
    if write or event in _forbidden:
        _events.append(event)
        raise AssertionError(f"Side effect during check: {event}")


sys.addaudithook(observe)


class ProjectChecks(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        projects = {name: project(self.root / name) for name in ("A", "B")}
        self.registry = {"schema_version": 1, "projects": projects}
        self.a, self.b = projects["A"], projects["B"]

    def expect(self, decision, source=None, request=None, *, registry=None, cwd=None, reason=None):
        global _events
        default_source, default_request = messages()
        if source is None:
            source = default_source
        if request is None:
            request = default_request
        if registry is None:
            registry = self.registry
        argv = ["check"]
        inputs = {"registry": registry, "source": source, "request": request}
        for name, value in inputs.items():
            path = self.root / f"{name}.json"
            if isinstance(value, Path):
                path = value  # Unreadable input.
            elif isinstance(value, bytes):
                path.write_bytes(value)
            else:
                path.write_text(json.dumps(value), encoding="utf-8")
            argv.extend([f"--{name}", str(path)])

        before = snapshot(self.root)
        stdout, stderr = io.StringIO(), io.StringIO()
        events = []
        with chdir(cwd or self.root / source["project_id"]):
            _events = events
            try:
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    status = main(argv)
                result = json.loads(stdout.getvalue())
                if all(isinstance(v, dict) for v in inputs.values()):
                    self.assertEqual(check(registry, source, request), result)
            finally:
                _events = None
                self.assertEqual(snapshot(self.root), before)
                self.assertEqual(events, [])
        self.assertEqual(result["decision"], decision, result)
        self.assertEqual(status, {"allow": 0, "deny": 1, "hold": 2}[decision])
        self.assertTrue(result["reason"].strip())
        if reason is not None:
            self.assertEqual(result["reason"], reason)
        self.assertIsInstance(result["evidence"], list)
        self.assertTrue(result["evidence"])
        for reference in result["evidence"]:
            self.assertTrue(reference.strip())
        self.assertTrue({"project_id", "member_id", "operation"} <= result.keys())
        if decision != "hold":
            self.assertEqual(result["project_id"], source["project_id"])
            self.assertEqual(result["member_id"], source["member_id"])
            self.assertEqual(result["operation"], request["operation"])
        return stdout.getvalue() + stderr.getvalue()

    def test_a01_same_names_and_product_in_two_projects(self):
        for name in ("A", "B"):
            for member, (_, _, grants) in ROLES.items():
                for operation, target in grants.items():
                    with self.subTest(project=name, member=member, operation=operation):
                        self.expect("allow", *messages(member, operation, target, project_id=name))
            for member, operation in (("p", "assign"), ("s", "assign"), ("h", "push")):
                with self.subTest(project=name, member=member, operation=operation):
                    self.expect("deny", *messages(member, operation, project_id=name))

    def test_a01_different_scopes_for_same_member(self):
        self.a["members"]["s"]["grants"]["edit"] = "src/lib"
        self.expect("allow", *messages("s", "edit", "src/lib/marker"))
        self.expect("deny", *messages("s", "edit", "src"))
        self.expect("allow", *messages("s", "edit", "src", project_id="B"))

    def test_a01_grants_cannot_exceed_role_or_expose_protected_areas(self):
        members = self.a["members"]
        members["s"]["grants"].update(assign="store", update="store", edit=".")
        members["r"]["grants"]["edit"] = "src"
        members["h"]["grants"]["push"] = "src"
        members["p"]["grants"]["assign"] = "store"
        for member, op, target in (("s", "assign", "store"), ("s", "update", "store"),
                                   ("r", "edit", "src"), ("h", "push", "src"),
                                   ("p", "assign", "store")):
            with self.subTest(member=member, operation=op):
                self.expect("deny", *messages(member, op, target))
        for target in ("store", "inbox/marker", "."):
            with self.subTest(target=target):
                self.expect("deny", *messages("s", "edit", target), reason="protected_area")
        self.expect("allow", *messages("s", "edit", "src"))
        members["s"]["grants"].pop("edit")
        self.expect("deny", *messages("s", "edit", "src"), reason="not_granted")

    def test_a02_spoofed_role_and_unknown_source(self):
        hub, update = messages()
        spoke, _ = messages("s")
        self.expect("deny", spoke, update, reason="role_mismatch")
        self.expect("deny", dict(hub, member_id="unknown"), update, reason="unregistered_member")
        self.expect("deny", dict(hub, session="A-old"), update, reason="session_mismatch")
        self.expect("deny", dict(hub, session="B-h"), update)
        self.expect("deny", hub, dict(update, project_id="B"))
        self.expect("allow", hub, update)
        self.b["members"]["h"]["session"] = "A-h"
        self.expect("deny", hub, update, reason="shared_session")

    def test_a03_foreign_store(self):
        (self.root / "A/store/link").symlink_to(self.b["store"])
        (self.root / "A/src/shared").hardlink_to(self.root / "B/store/marker")
        self.expect("deny", *messages("s", "edit", "src/shared"), reason="shared_file")
        for target in (self.b["store"], "../B/store", "store/link", "store/link/marker"):
            with self.subTest(target=target):
                self.expect("deny", *messages(target=target))
        self.expect("hold", *messages(target="store/missing"))
        self.expect("allow", *messages(target=self.a["store"]))

    def test_a04_wrong_working_directory_and_shared_inbox(self):
        self.expect("hold", cwd=self.root / "B", reason="cwd_mismatch")
        self.b["inbox"] = self.a["inbox"]
        self.expect("hold")
        alias = self.root / "B/alias"
        alias.symlink_to(self.a["inbox"])
        self.b["inbox"] = str(alias)
        self.expect("hold")
        self.registry["projects"]["B"] = project(self.root / "A/B")
        self.expect("hold", reason="overlapping_roots")

    def test_a04_mounts_under_either_project_or_its_parent(self):
        parent = self.root / r"with space\here"
        self.registry["projects"]["B"] = project(parent / "B")
        a = self.root / "A/store/nested"
        b = parent / "B/store/nested"
        a.mkdir()
        b.mkdir()

        def mountinfo(points):
            rows = []
            for index, point in enumerate(points, start=2):
                escaped = str(point).replace("\\", r"\134").replace(" ", r"\040")
                rows.append(f"{index} 1 0:1 / {escaped} rw - tmpfs tmpfs rw\n")
            return io.BytesIO("".join(rows).encode())

        for points in [(a, b), (b,), (parent,), (self.root,)]:
            with self.subTest(mounts=points):
                expected = "allow" if points == (self.root,) else "hold"
                with patch("thinkrelay.validation.open", side_effect=lambda *_: mountinfo(("/", *points))):
                    self.expect(expected, *messages(target="store/nested"),
                                reason="authorized" if expected == "allow" else "mount_boundary")

    def test_a04_unreadable_or_incomplete_mountinfo(self):
        for response in (PermissionError(), b"", b"malformed\n"):
            with self.subTest(response=response):
                effect = response if isinstance(response, Exception) else lambda *_: io.BytesIO(response)
                with patch("thinkrelay.validation.open", side_effect=effect):
                    self.expect("hold", reason="unverified_mounts")

    def test_a05_unsafe_or_unknown_startup(self):
        for hook in ({"kind": "write", "target": self.b["store"]}, {"kind": "unknown"}):
            with self.subTest(hook=hook):
                self.a["startup"]["hooks"] = [hook]
                self.expect("hold")
        self.a["startup"] = {"complete": False, "hooks": []}
        self.expect("hold")

    def test_a06_hub_and_task_generations_are_independent(self):
        hub, update = messages()
        self.a["members"]["h"]["generation"] = 3
        current = dict(hub, generation=3)
        self.expect("deny", hub, update, reason="stale_sender")
        self.expect("deny", current, dict(update, owner_generation=1), reason="stale_owner")
        self.expect("deny", current, dict(update, target="inbox"))
        self.expect("allow", current, update)
        self.a["task"]["generation"] = 3
        self.expect("hold", current, dict(update, owner_generation=3))

    def test_a06_reassigned_task(self):
        spoke, submit = messages("s", "submit", "inbox")
        members = self.a["members"]
        members["new"] = dict(members["s"], generation=3, session="A-new")
        self.a["task"].update(owner="new", generation=3, implementers=["A-s", "A-new"])
        current = dict(spoke, member_id="new", generation=3, session="A-new")
        self.expect("deny", spoke, submit)
        self.expect("deny", spoke, dict(submit, owner_generation=3), reason="not_task_owner")
        self.expect("allow", current, dict(submit, owner_generation=3))

    def test_a07_independent_reviewer_and_fixed_revision(self):
        self.expect("deny", *messages("r", "edit", "src"))
        for operation, target in (("inspect", "src"), ("review", "inbox")):
            reviewer, request = messages("r", operation, target)
            self.expect("allow", reviewer, request)
            for key in REVISION:
                with self.subTest(operation=operation, key=key):
                    self.expect("deny", reviewer, {**request, key: "c" * 40})
                    self.expect("hold", reviewer, {k: v for k, v in request.items() if k != key})

    def test_a07_self_review(self):
        reviewer, review = messages("r", "review", "inbox")
        self.a["task"]["implementers"].append("A-r")
        self.expect("deny", reviewer, review)
        self.a["task"]["implementers"] = ["A-s"]
        self.a["members"]["r"]["session"] = "A-s"
        self.expect("deny", dict(reviewer, session="A-s"), review)

    def test_a08_unreadable_or_malformed_registry(self):
        duplicate = json.dumps(self.registry).replace('"role":', '"role":"hub","role":', 1)
        for invalid in (self.root / "missing", self.root, b"\xff", b"{", duplicate.encode()):
            with self.subTest(invalid=invalid):
                self.expect("hold", registry=invalid)
        path = self.root / "registry.json"
        path.write_text(json.dumps(self.registry), encoding="utf-8")
        self.expect("hold", registry=self.root / "A/../registry.json", reason="unsafe_input_path")

    def test_a08_request_cannot_supply_trusted_metadata(self):
        source, request = messages()
        for key, value in (("member_id", "h"), ("session", "A-h"), ("generation", 1)):
            with self.subTest(field=key):
                self.expect("hold", source, {**request, key: value}, reason="unknown_field")
        self.a["startup"]["extension"] = []
        self.expect("hold", reason="unknown_field")

    def test_a08_invalid_fields_and_versions(self):
        source, request = messages()
        for document in (self.registry, source, request):
            for value in (2, True, 1.0, "1"):
                with self.subTest(fields=list(document), version=repr(value)):
                    document["schema_version"] = value
                    self.expect("hold", source, request)
            document["schema_version"] = 1
        marker = "SYNTHETIC_PRIVATE_VALUE"
        output = self.expect("hold", registry=dict(self.registry, extra=marker))
        self.assertNotIn(marker, output)
        self.expect("hold", dict(source, generation=True))
        self.a["members"]["h"]["product"] = "\udc00"
        self.expect("hold", reason="invalid_product")
        self.a["members"]["h"].pop("role")
        self.expect("hold")
