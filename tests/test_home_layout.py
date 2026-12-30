"""専用の一時領域に置いた合成ファイルだけで配置検査を確認する。"""

from contextlib import ExitStack
from itertools import product
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from thinkrelay.home_layout import inspect_layout


CODEX = "codex"
CLAUDE = "claude-code"
BIN = Path(".local/share/codex/0.180.0/bin/codex")
ENTRY = Path(".local/bin/codex")
LOGIN = Path(".codex/auth.json")
META = Path(".claude.json")
PRIVATE = "PRIVATE-SENTINEL"


def dummy(path, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(PRIVATE)
    path.chmod(mode)


def fake_tool(home, *, claude=False, relative=False, target=None):
    binary, entry, login = home / BIN, home / ENTRY, home / LOGIN
    if claude:
        binary = home / ".local/share/claude/versions/2.1.358"
        entry = home / ".local/bin/claude"
        login = home / ".claude/.credentials.json"
        dummy(home / META)
    dummy(binary, 0o700)
    dummy(login)
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.symlink_to(target or (os.path.relpath(binary, entry.parent) if relative else binary))


def altered(info, **changes):
    attrs = {key: getattr(info, key) for key in dir(info) if key.startswith("st_")}
    attrs.update(changes)
    return SimpleNamespace(**attrs)


class Layout(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.base / PRIVATE
        self.home.mkdir(mode=0o700)

    def findings(self, result):
        encoded = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(PRIVATE, encoded)
        self.assertNotIn("/", encoded)
        self.assertEqual(result["authentication"], "not_checked")
        self.assertEqual(result["billing"], "not_checked")
        self.assertIs(result["launch_authorized"], False)
        findings = result["findings"]
        self.assertEqual(result["status"], "hold" if findings else "layout_only")
        for row in findings:
            self.assertEqual(set(row), {"adapter", "component", "reason", "action"})
            self.assertTrue(row["action"])
        return [(f["adapter"], f["component"], f["reason"]) for f in findings]

    def test_layout_only_never_reads_contents_runs_or_writes(self):
        fake_tool(self.home)
        fake_tool(self.home, claude=True, relative=True)
        original = os.open

        def directory(name, flags, *, dir_fd):
            self.assertEqual(flags, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
            return original(name, flags, dir_fd=dir_fd)

        with ExitStack() as stack:
            stack.enter_context(patch("os.open", directory))
            for name in ("builtins.open", "io.open", "os.read", "os.write", "os.mkdir",
                         "os.chmod", "os.unlink", "socket.socket", "subprocess.Popen"):
                stack.enter_context(patch(name, side_effect=AssertionError))
            result = inspect_layout(self.home, (k for k in (CODEX, CLAUDE, CODEX)))
        self.assertEqual(self.findings(result), [])
        self.assertEqual(set(result), {"status", "findings", "authentication", "billing",
                                      "launch_authorized"})

    def test_invalid_arguments_are_held_before_access(self):
        def interrupted():
            yield CODEX
            raise RuntimeError(PRIVATE)

        with patch("os.open", side_effect=AssertionError), patch("os.stat", side_effect=AssertionError):
            for invalid in (None, str(self.home), Path("/"), Path("//invalid"), Path("relative"),
                            self.home / "..", self.home / "bad\0name"):
                self.assertEqual(self.findings(inspect_layout(invalid, [CODEX])),
                                 [("common", "home", "unsafe_path")])
            for invalid in (None, [], "", CODEX, [PRIVATE], [CLAUDE, None], [[]], interrupted()):
                self.assertEqual(self.findings(inspect_layout(self.home, invalid)),
                                 [("common", "adapters", "invalid_adapters")])

    def test_only_selected_tool_and_no_duplicate_findings(self):
        fake_tool(self.home)
        real = os.stat

        def selected(name, **kw):
            self.assertNotIn("claude", str(name))
            return real(name, **kw)

        with patch("os.stat", selected):
            self.assertEqual(self.findings(inspect_layout(self.home, [CODEX, CODEX])), [])
        first = inspect_layout(self.home, [CLAUDE])
        self.assertEqual(first, inspect_layout(self.home, [CLAUDE, CLAUDE]))
        self.assertEqual(self.findings(first), [(CLAUDE, c, "missing") for c in
                         ("binary_parent", "launcher", "login_parent", "metadata")])
        self.assertIn("2.1.358", first["findings"][0]["action"])
        self.assertIn("Claude.ai", first["findings"][-1]["action"])

    def test_missing_parents_order_and_guidance(self):
        result = inspect_layout(self.home, [CODEX, CLAUDE])
        self.assertEqual(self.findings(result), [(a, c, "missing") for a in (CLAUDE, CODEX)
                         for c in ("binary_parent", "launcher_parent", "login_parent", "metadata")
                         if a == CLAUDE or c != "metadata"])
        self.assertIn("0.180.0", result["findings"][-1]["action"])
        self.assertIn("ChatGPT", result["findings"][-1]["action"])

    def test_home_and_ancestor_boundaries(self):
        fake_tool(self.home)
        link = self.base / "ancestor"
        link.symlink_to(self.base)
        self.assertEqual(self.findings(inspect_layout(link / PRIVATE, [CODEX])),
                         [("common", "home", "symlink")])
        self.base.chmod(0o1777)
        self.assertEqual(self.findings(inspect_layout(self.home, [CODEX])), [])
        self.home.chmod(0o750)
        self.assertEqual(self.findings(inspect_layout(self.home, [CODEX])),
                         [("common", "home", "permissions")])
        self.assertEqual(self.findings(inspect_layout(self.base / "absent", [CODEX])),
                         [("common", "home", "missing")])

    def test_unsafe_parent_is_not_traversed(self):
        real = os.stat
        for kind in ("permissions", "symlink", "wrong_type", "owner"):
            home = self.base / kind
            home.mkdir(mode=0o700)
            folder = home / ".codex"
            if kind == "symlink":
                folder.symlink_to(self.home)
            elif kind == "wrong_type":
                dummy(folder)
            else:
                folder.mkdir()
                folder.chmod(0o775 if kind == "permissions" else 0o700)

            def no_login(name, **kw):
                self.assertNotEqual(name, "auth.json")
                info = real(name, **kw)
                if kind == "owner" and name == ".codex":
                    return altered(info, st_uid=os.geteuid()+1)
                return info

            with self.subTest(kind=kind), patch("os.stat", no_login):
                result = inspect_layout(home, [CODEX])
                self.assertIn((CODEX, "login_parent", kind), self.findings(result))

    def test_launcher_is_exact_direct_link(self):
        for i, target in enumerate((PRIVATE, "../share/./codex/0.180.0/bin/codex",
                                    str(self.base / PRIVATE), "../bin/codex")):
            home = self.base / str(i)
            home.mkdir(mode=0o700)
            fake_tool(home, target=target)
            self.assertEqual(self.findings(inspect_layout(home, [CODEX])),
                             [(CODEX, "launcher", "wrong_target")])
        dummy(self.home / ENTRY)
        self.assertIn((CODEX, "launcher", "wrong_type"),
                      self.findings(inspect_layout(self.home, [CODEX])))

    def test_binary_and_login_modes(self):
        fake_tool(self.home)
        for mode in (0o600, 0o720, 0o702, 0o4700, 0o2700):
            (self.home / BIN).chmod(mode)
            (self.home / LOGIN).chmod(0o640)
            self.assertEqual(self.findings(inspect_layout(self.home, [CODEX])),
                             [(CODEX, "binary", "permissions"), (CODEX, "login", "permissions")])

    def test_linked_and_empty_files(self):
        for leaf, kind in ((BIN, "binary"), (LOGIN, "login")):
            (self.home / leaf).parent.mkdir(parents=True)
            (self.home / leaf).symlink_to(self.base / PRIVATE)
            self.assertIn((CODEX, kind, "symlink"), self.findings(inspect_layout(self.home, [CODEX])))
        other = self.base / "other"
        other.mkdir(mode=0o700)
        fake_tool(other)
        (other / "alias").hardlink_to(other / LOGIN)
        (other / BIN).write_bytes(b"")
        self.assertEqual(self.findings(inspect_layout(other, [CODEX])),
                         [(CODEX, "binary", "empty"), (CODEX, "login", "hardlink")])

    def test_metadata_limit_and_private_mode(self):
        fake_tool(self.home, claude=True)
        meta = self.home / META
        for n in (0, 4*1024*1024, 4*1024*1024+1):
            os.truncate(meta, n)
            reason = "empty" if not n else "oversized" if n > 4*1024*1024 else None
            self.assertEqual(self.findings(inspect_layout(self.home, [CLAUDE])),
                             [(CLAUDE, "metadata", reason)] if reason else [])
        os.truncate(meta, 1)
        meta.chmod(0o644)
        self.assertEqual(self.findings(inspect_layout(self.home, [CLAUDE])),
                         [(CLAUDE, "metadata", "permissions")])

    def test_leaf_types_owners_and_late_changes(self):
        fake_tool(self.home, claude=True)
        real = os.stat
        entries = (("2.1.358", "binary"), ("claude", "launcher"),
                   (".credentials.json", "login"), (".claude.json", "metadata"))
        for (leaf, component), kind in product(entries, ("wrong_type", "owner", "changed", "unverified")):
            seen = 0

            def inspect_leaf(name, **kwargs):
                nonlocal seen
                info = real(name, **kwargs)
                if name == leaf and not stat.S_ISDIR(info.st_mode):
                    seen += 1
                    if kind == "wrong_type":
                        return altered(info, st_mode=0o40700)
                    if kind == "owner":
                        return altered(info, st_uid=os.geteuid()+1)
                    if seen == 2:
                        if kind == "changed":
                            return altered(info, st_ino=info.st_ino+1)
                        raise OSError(PRIVATE)
                return info

            with self.subTest(component=component, kind=kind), patch("os.stat", inspect_leaf):
                self.assertEqual(self.findings(inspect_layout(self.home, [CLAUDE])),
                                 [(CLAUDE, component, kind)])

    def test_parent_replaced_between_stat_and_open(self):
        fake_tool(self.home)
        real = os.open
        touched = []

        def swapped(name, flags, *, dir_fd):
            touched.append(name)
            if name == ".local":
                return real(self.base, flags)
            return real(name, flags, dir_fd=dir_fd)

        with patch("os.open", swapped):
            self.assertEqual(self.findings(inspect_layout(self.home, [CODEX])),
                             [(CODEX, kind, "changed") for kind in ("binary_parent", "launcher_parent")])
        self.assertNotIn("share", touched)
        self.assertNotIn("bin", touched)

    def test_link_read_error_is_sanitized(self):
        fake_tool(self.home)
        with patch("os.readlink", side_effect=PermissionError(PRIVATE)):
            self.assertEqual(self.findings(inspect_layout(self.home, [CODEX])),
                             [(CODEX, "launcher", "unverified")])
