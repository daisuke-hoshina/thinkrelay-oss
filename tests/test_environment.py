"""Hook の有無と読み取り境界を、専用の合成ディレクトリだけで検査する。"""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
import unittest
from unittest.mock import patch

from thinkrelay.environment import hook_findings


CLAUDE = ".claude/settings.json"
LOCAL = ".claude/settings.local.json"
CODEX = ".codex/hooks.json"
CONFIG = ".codex/config.toml"
UNVERIFIED = "hook_config_unverified"
PROJECT = "project_hooks"
GLOBAL = "global_hooks"


def write(root, name, contents=b"{}", mode=0o600):
    path = root / name
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with path.open("xb") as output:
        output.write(contents)
    path.chmod(mode)
    return path


class EnvironmentCase(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory())).absolute()
        self.root = self.location()
        self.home = self.location()

    def location(self):
        return Path(mkdtemp(dir=self.temp))

    def check(self, root, *expected, **options):
        stream = StringIO()
        with redirect_stderr(stream), redirect_stdout(stream):
            result = hook_findings(root, **options)
        self.assertEqual(stream.getvalue(), "")
        self.assertEqual(result, sorted(expected))


class DeclarationTests(EnvironmentCase):
    def test_no_implicit_home(self):
        write(self.home, CLAUDE, b'{"hooks": {}}')
        with patch.object(Path, "home", side_effect=AssertionError):
            self.check(self.root)
            self.check(self.root, GLOBAL, home=self.home)

    def test_each_location_in_each_scope(self):
        cases = ((CLAUDE, b'{"hooks":{"SessionStart":[{"command":"private-example"}]}}'),
                 (LOCAL, b'{"disableAllHooks":true}'), (CODEX, b'{"hooks":{}}'),
                 (CONFIG, b"[features]\ncodex_hooks = false\n"))
        for name, payload in cases:
            with self.subTest(name=name):
                area = self.location()
                write(area, name, payload)
                self.check(area, PROJECT)
                self.check(self.root, GLOBAL, home=area)

    def test_empty_and_unrelated_settings(self):
        write(self.root, CODEX)
        write(self.root, CLAUDE, b'{"model":"example", "theme":"hooks in a value"}')
        write(self.root, LOCAL, b'{"permissions":{"allow":[]}}')
        write(self.root, CONFIG, b'# hooks = true\n[tui]\nstatus_line=["model-name"]\n')
        self.check(self.root)

    def test_unknown_disabled_and_nested_hook_declarations(self):
        for name, payload in ((CLAUDE, b'{"hooks":null}'), (LOCAL, b'{"hooks":false}'),
                              (LOCAL, b'{"allowManagedHooksOnly":false}'),
                              (CODEX, b'{"hooks":{"UnknownEvent":false}}'),
                              (CONFIG, b'[[hooks.NewEvent]]\nenabled=false'),
                              (CONFIG, b'profiles.example.hooks = []'),
                              (CONFIG, b'[features]\nhooks = false'),
                              (CLAUDE, b'{"nested":[{"futureHooks": []}]}')):
            with self.subTest(name=name, payload=payload):
                area = self.location()
                write(area, name, payload)
                self.check(area, PROJECT)

    def test_related_commands_are_not_launched(self):
        for name, payload in ((CLAUDE, b'{"statusLine":{"type":"command","command":"example"}}'),
                              (LOCAL, b'{"apiKeyHelper":"example"}'), (CONFIG, b'notify=["example"]')):
            with self.subTest(name=name):
                area = self.location()
                write(area, name, payload)
                with patch("subprocess.Popen", side_effect=AssertionError), patch("os.system", side_effect=AssertionError):
                    self.check(area, PROJECT)

    def test_reasons_are_sorted_and_deduplicated_across_files(self):
        for area in (self.root, self.home):
            write(area, CLAUDE, b'{"hooks": {}}')
            write(area, LOCAL, b'{"hooks": []}')
            write(area, CONFIG, b'invalid private-example')
        self.check(self.root, PROJECT, GLOBAL, UNVERIFIED, home=self.home)

    def test_ambiguous_invalid_or_nonfinite_documents(self):
        for name, payload in ((CODEX, b'{"unknown":{}}'), (CLAUDE, b"[]"), (CLAUDE, b"null"),
                              (CLAUDE, b'{"x":{"a":1,"a":2}}'),
                              (CLAUDE, br'{"hooks":{},"h\u006foks":{}}'),
                              (CLAUDE, br'{"x":"\ud800"}'), (CLAUDE, b'{"x":1e999}'),
                              (CLAUDE, b'{"x":NaN}'), (LOCAL, b"\xff"), (CONFIG, b"\xff"),
                              (CONFIG, b"a=1\na=2"), (CONFIG, b"a=nan"), (CONFIG, b"a=inf"),
                              (CONFIG, b"[invalid"), (LOCAL, b'{"x":' * 1000 + b"0" + b"}" * 1000)):
            with self.subTest(name=name, payload=payload[:50]):
                area = self.location()
                write(area, name, payload)
                self.check(area, UNVERIFIED)

    def test_exact_file_limit_and_one_byte_over(self):
        write(self.root, CLAUDE, b"{}" + b" " * 65534)
        self.check(self.root)
        write(self.home, CONFIG, b"#" * 65537)
        with patch("os.read", side_effect=AssertionError):
            self.check(self.home, UNVERIFIED)


class DetailTests(EnvironmentCase):
    def test_fixed_categories_across_both_scopes_no_content_or_paths(self):
        write(self.root, CLAUDE, b'{"hooks":{"SessionStart":"private-example"}}')
        write(self.root, LOCAL, b'{"hooks":[]}')
        write(self.root, CODEX, b'{"hooks":[]} private-example')
        write(self.root, CONFIG, b"#" * 65537)
        write(self.home, CLAUDE, mode=0o620)
        write(self.home, CODEX).parent.chmod(0o775)
        details = set()
        self.check(self.root, PROJECT, UNVERIFIED, home=self.home, details=details)
        self.assertEqual(details, {
            ("project", "claude-code", "declaration"), ("project", "codex", "parse_error"),
            ("project", "codex", "oversized"), ("home", "claude-code", "file_permissions"),
            ("home", "codex", "directory_permissions"),
        })

    def test_unreadable_unsafe_and_unparseable_are_not_declarations(self):
        (self.root / ".claude").symlink_to(self.home)
        write(self.root, CONFIG, b'[hooks]\n')
        write(self.home, CLAUDE, b'{"hooks":{},"hooks":{}}')
        write(self.home, CONFIG, b"not private-example")
        read = os.read

        def guard(fd, size):
            if size == len(b'[hooks]\n'):
                raise PermissionError("private-example")
            return read(fd, size)

        details = set()
        with patch("os.read", guard):
            self.check(self.root, UNVERIFIED, home=self.home, details=details)
        self.assertEqual(details, {
            ("project", "claude-code", "unsafe_path"), ("project", "codex", "unreadable"),
            ("home", "claude-code", "parse_error"), ("home", "codex", "parse_error"),
        })

    def test_changed_after_read_is_attributed_to_original_scope(self):
        earlier = write(self.root, CLAUDE)
        write(self.home, CONFIG, b'[hooks]\n')
        read = os.read

        def change(fd, size):
            if size > 2:
                earlier.chmod(0o640)
            return read(fd, size)

        details = set()
        with patch("os.read", change):
            self.check(self.root, GLOBAL, UNVERIFIED, home=self.home, details=details)
        self.assertEqual(details, {("project", "claude-code", "changed"),
                                   ("home", "codex", "declaration")})

    def test_close_failure_holds_and_retains_source_scope(self):
        path = write(self.root, CLAUDE)
        original = os.close
        target = path.stat()

        def fail(fd):
            tracked = os.path.samestat(target, os.fstat(fd))
            original(fd)
            if tracked:
                raise OSError("private-example")

        details = set()
        with patch("os.close", fail):
            self.check(self.root, UNVERIFIED, home=self.home, details=details)
        self.assertEqual(details, {("project", "claude-code", "unreadable")})

    def test_base_permissions_and_missing_home_do_not_hide_project_issue(self):
        write(self.root, CONFIG, b"notify=[]")
        self.home.chmod(0o775)
        for location, kind in ((self.home, "directory_permissions"),
                               (self.home / "not-present", "unreadable")):
            details = set()
            self.check(self.root, PROJECT, UNVERIFIED, home=location, details=details)
            self.assertEqual(details, {("home", "common", kind),
                                       ("project", "codex", "declaration")})


class BoundaryTests(EnvironmentCase):
    def test_only_named_files_read_and_no_metadata_change(self):
        data = b'{"model":"example"}'
        path = write(self.root, LOCAL, data)
        before = path.stat()
        write(self.root, ".claude/unrelated.json", b"private-example")
        write(self.root, ".codex/auth.json", b"private-example")
        write(self.root, "settings.json", b"private-example")
        write(self.home, CLAUDE, b"private-example")
        read = os.read

        def guarded(fd, size):
            self.assertTrue(os.path.samestat(os.fstat(fd), before))
            return read(fd, size)

        with patch("os.read", guarded), patch("os.listdir", side_effect=AssertionError), \
                patch("os.scandir", side_effect=AssertionError):
            self.check(self.root)
        after = path.stat()
        for field in ("st_atime_ns", "st_mtime_ns", "st_ctime_ns", "st_mode", "st_ino", "st_size"):
            self.assertEqual(getattr(before, field), getattr(after, field), field)
        self.assertEqual(path.read_bytes(), data)

    def test_invalid_or_missing_bases(self):
        for path in ("relative", Path("relative"), self.root / "missing", self.root / "..", None):
            with self.subTest(path=path):
                self.check(path, UNVERIFIED)
        self.check(self.root, UNVERIFIED, home=self.home / "absent")

    def test_symlinks_at_any_level_are_rejected_before_reading(self):
        write(self.home, CLAUDE, b'{"hooks": {}}')
        (self.root / "alias").symlink_to(self.home, target_is_directory=True)
        (self.root / ".claude").symlink_to(self.home / ".claude", target_is_directory=True)
        (self.root / ".codex").mkdir(mode=0o700)
        (self.root / CONFIG).symlink_to(self.home / CLAUDE)
        (self.root / CODEX).symlink_to("missing")
        with patch("os.read", side_effect=AssertionError):
            self.check(self.root, UNVERIFIED)
            self.check(self.root / "alias", UNVERIFIED)
            self.check(self.root / "alias" / ".claude", UNVERIFIED)

    def test_hard_links_and_special_files_are_not_read(self):
        source = write(self.home, "unrelated")
        (self.root / ".claude").mkdir(mode=0o700)
        (self.root / CLAUDE).hardlink_to(source)
        os.mkfifo(self.root / LOCAL, mode=0o600)
        (self.root / ".codex").mkdir(mode=0o700)
        (self.root / CODEX).mkdir(mode=0o700)
        with patch("os.read", side_effect=AssertionError):
            self.check(self.root, UNVERIFIED)

    def test_file_ownership_and_permissions(self):
        for mode in (0, 0o200, 0o620, 0o602):
            area = self.location()
            write(area, CLAUDE, mode=mode)
            with self.subTest(mode=mode), patch("os.read", side_effect=AssertionError):
                self.check(area, UNVERIFIED)
        write(self.root, CLAUDE)
        with patch("os.geteuid", return_value=os.geteuid() + 1):
            self.check(self.root, UNVERIFIED)

    def test_writable_directories_are_not_trusted(self):
        for which in ("base", "settings"):
            area = self.location()
            path = write(area, CLAUDE)
            (area if which == "base" else path.parent).chmod(0o770)
            with self.subTest(which=which), patch("os.read", side_effect=AssertionError):
                self.check(area, UNVERIFIED)

    def test_descriptors_closed_on_success_failure_and_raced_permissions(self):
        write(self.root, CLAUDE)
        write(self.home, CONFIG, b"invalid-config")
        opened = set()
        real_open, real_close = os.open, os.close

        def track_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            opened.add(fd)
            return fd

        def track_close(fd):
            opened.remove(fd)
            real_close(fd)

        with patch("os.open", track_open), patch("os.close", track_close):
            self.check(self.root)
            self.assertFalse(opened)
            self.check(self.root, UNVERIFIED, home=self.home)
            self.assertFalse(opened)
            with patch("os.read", side_effect=PermissionError("private-example")):
                self.check(self.root, UNVERIFIED)
            self.assertFalse(opened)


class RaceTests(EnvironmentCase):
    def test_extremely_long_dotted_key_stops_before_toml_parser(self):
        write(self.root, CONFIG, b"a." * 30000 + b"last = 0")
        with patch("tomllib.loads", side_effect=AssertionError):
            self.check(self.root, UNVERIFIED)

    def test_bad_trailing_data_overrides_early_declaration(self):
        write(self.root, CLAUDE, b'{"hooks":{}} private-example')
        write(self.home, CONFIG, b'[hooks]\n[invalid')
        self.check(self.root, UNVERIFIED, home=self.home)

    def test_incomplete_read_even_when_prefix_is_valid(self):
        write(self.root, CLAUDE, b"{} extra-data")
        with patch("os.read", return_value=b"{}"):
            self.check(self.root, UNVERIFIED)

    def test_config_replaced_between_stat_and_open(self):
        path = write(self.root, CLAUDE)
        real_open = os.open

        def race(name, flags, **kwargs):
            if name == path.name:
                path.rename(path.with_suffix(".old"))
                write(self.root, CLAUDE, b'{"hooks":{}}')
            return real_open(name, flags, **kwargs)

        with patch("os.open", race), patch("os.read", side_effect=AssertionError):
            self.check(self.root, UNVERIFIED)

    def test_growing_file_does_not_increase_read_bound(self):
        path = write(self.root, CLAUDE)
        read = os.read
        requests = []

        def grow(fd, size):
            requests.append(size)
            with path.open("ab") as stream:
                stream.write(b" " * 100)
            return read(fd, size)

        with patch("os.read", grow):
            self.check(self.root, UNVERIFIED)
        self.assertEqual(requests, [2])

    def test_late_change_to_earlier_settings_in_another_directory(self):
        path = write(self.root, CLAUDE)
        write(self.home, CONFIG, b'model = "example"')
        read = os.read

        def race(fd, size):
            if size > 2:
                with path.open("ab") as stream:
                    stream.write(b" not-valid")
            return read(fd, size)

        with patch("os.read", race):
            self.check(self.root, UNVERIFIED, home=self.home)

    def test_newly_created_settings_trigger_recheck(self):
        (self.root / ".claude").mkdir(mode=0o700)
        write(self.root, CONFIG, b'model = "example"')
        read = os.read

        def race(fd, size):
            write(self.root, LOCAL, b'{"hooks":{}}')
            return read(fd, size)

        with patch("os.read", race):
            self.check(self.root, UNVERIFIED)

    def test_settings_directory_swapped_during_read(self):
        path = write(self.root, CLAUDE)
        read = os.read

        def race(fd, size):
            path.parent.rename(self.root / "old")
            path.parent.symlink_to(self.home, target_is_directory=True)
            return read(fd, size)

        with patch("os.read", race):
            self.check(self.root, UNVERIFIED)
