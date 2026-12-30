"""Synthetic in-memory wheels. No pip, build backend or application execution."""

from base64 import urlsafe_b64encode
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import stat
import struct
import unittest
import zipfile

from thinkrelay.wheel_package import inspect_wheel


_VERSION = "0.5.1.dev1"
_PREFIX = f"thinkrelay-{_VERSION}.dist-info/"


def _contents(version=_VERSION, files=None):
    prefix = f"thinkrelay-{version}.dist-info/"
    members = {
        "thinkrelay/__init__.py": b"",
        "thinkrelay/__main__.py": b"from .cli import main\n\nraise SystemExit(main())\n",
        "thinkrelay/cli.py": (f"def main():\n    print('thinkrelay {version}')\n"
                             "    return 0\n").encode(),
        "thinkrelay/project.py": b"",
        "thinkrelay/hub.py": b"",
        prefix + "METADATA": (f"Metadata-Version: 2.4\nName: thinkrelay\nVersion: {version}\n"
                              "Requires-Python: >=3.12\n\nExample\n").encode(),
        prefix + "WHEEL": (b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
                           b"Tag: py3-none-any\n\n"),
        prefix + "entry_points.txt": b"[console_scripts]\nthinkrelay = thinkrelay.cli:main\n",
        prefix + "top_level.txt": b"thinkrelay\n",
    }
    if "b" in version:
        members[prefix + "licenses/LICENSE"] = (Path(__file__).parents[1] / "LICENSE").read_bytes()
        members[prefix + "METADATA"] = (b"License-Expression: Apache-2.0\nLicense-File: LICENSE\n"
                                         b"Dynamic: license-file\n" + members[prefix + "METADATA"])
    members.update(files or {})
    return members


def _record(members, prefix=_PREFIX):
    rows = []
    for path, data in members.items():
        value = urlsafe_b64encode(sha256(data).digest()).rstrip(b"=").decode()
        rows.append(f"{path},sha256={value},{len(data)}")
    rows.append(prefix + "RECORD,,")
    return ("\n".join(rows) + "\n").encode()


def _archive(members, *, method=zipfile.ZIP_DEFLATED, mode=stat.S_IFREG | 0o644):
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for path, data in members.items():
            info = zipfile.ZipInfo(path)
            info.create_system = 3
            info.external_attr = mode << 16
            archive.writestr(info, data, compress_type=method)
    return stream.getvalue()


def _wheel(members, prefix=_PREFIX, **options):
    complete = {**members, prefix + "RECORD": _record(members, prefix)}
    return _archive(complete, **options)


def make_wheel(version="0.5.1.dev1", *, files=None) -> bytes:
    """Build a small candidate, replacing or adding module paths from files."""
    return _wheel(_contents(version, files), f"thinkrelay-{version}.dist-info/")


class WheelPackage(unittest.TestCase):
    def invalid(self, value):
        with self.assertRaises(ValueError) as caught:
            inspect_wheel(value)
        self.assertEqual(caught.exception.args, ("invalid_wheel",))

    def test_all_files_and_old_versions_without_import(self):
        changes = {"thinkrelay/cli.py": b"raise AssertionError('never execute')\n"}
        for version in ("0.0.0", "0.1.0", "0.5.1.dev0", "10.11.22.dev33", _VERSION):
            with self.subTest(version=version):
                actual, contents = inspect_wheel(make_wheel(version, files=changes))
                self.assertEqual(actual, version)
                prefix = f"thinkrelay-{version}.dist-info/"
                expected = _contents(version, changes)
                expected[prefix + "RECORD"] = _record(expected, prefix)
                self.assertEqual(contents, expected)

    def test_both_methods_accepted_and_top_level_optional(self):
        items = _contents()
        items.pop(_PREFIX + "top_level.txt")
        items[_PREFIX + "METADATA"] = items[_PREFIX + "METADATA"].replace(
            b"\n\n", b"\nClassifier: Example\nClassifier: Other\n\n").replace(b"\n", b"\r\n")
        for mode in (0o600, 0o644, 0o664):
            for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                candidate = _wheel(items, mode=stat.S_IFREG | mode, method=method)
                self.assertEqual(inspect_wheel(candidate)[0], _VERSION)

    def test_versions(self):
        for version in ("1", "1.0", "v1.0.0", "01.0.0", "1.02.0", "1.0.00",
                        "1.0.0b", "1.0.0b01", "1.0.0.beta.1", "1.0.0b1.dev1",
                        "1.0.0.dev01", "1.0.0.dev", "1.0.0rc1", "1.0.0+local", "１.0.0"):
            with self.subTest(version=version):
                self.invalid(make_wheel(version))

    def test_beta_requires_exact_license_and_metadata(self):
        version = "1.0.0b1"
        prefix = f"thinkrelay-{version}.dist-info/"
        license_file = prefix + "licenses/LICENSE"
        metadata = prefix + "METADATA"
        items = _contents(version)
        self.assertEqual(inspect_wheel(_wheel(items, prefix))[0], version)
        for name in (license_file, metadata):
            self.invalid(_wheel({k: v for k, v in items.items() if k != name}, prefix))
        for path in (license_file, license_file + ".txt", prefix + "licenses/../LICENSE"):
            self.invalid(_wheel({**items, path: b"other"}, prefix))
        for old, new in ((b"Apache-2.0", b"MIT"), (b"LICENSE", b"NOTICE"),
                         (b"license-file", b"requires-dist"), (b"2.4", b"2.3")):
            self.invalid(_wheel({**items, metadata: items[metadata].replace(old, new)}, prefix))

    def test_only_required_layout(self):
        for member in ("thinkrelay/__init__.py", "thinkrelay/__main__.py", "thinkrelay/cli.py",
                       _PREFIX + "WHEEL", _PREFIX + "METADATA", _PREFIX + "entry_points.txt"):
            with self.subTest(member=member):
                items = _contents()
                items.pop(member)
                self.invalid(_wheel(items))
        self.invalid(_archive(_contents()))
        for path in ("../unsafe.py", "/thinkrelay/a.py", "thinkrelay/../module.py",
                     "thinkrelay/.hidden.py", "thinkrelay/a/b.py", "thinkrelay//a.py",
                     "thinkrelay/0.py", "thinkrelay/Hub.py", "thinkrelay\\other.py",
                     "thinkrelay/a.pyc", "thinkrelay/helper.so", "thinkrelay/links.pth",
                     "thinkrelay/a.py\n", "thinkrelay/é.py", "data/scripts/cli",
                     _PREFIX + "INSTALLER", "thinkrelay-0.3.0.dist-info/METADATA"):
            with self.subTest(path=path):
                self.invalid(make_wheel(files={path: b"example"}))
        for content in (b"\0", b"\xff"):
            self.invalid(make_wheel(files={"thinkrelay/helper.py": content}))

    def test_dependencies_and_ambiguous_headers(self):
        name = _PREFIX + "METADATA"
        raw = _contents()[name]
        for line in (b"Requires-Dist: other", b"requires-dist: other", b"Requires: other",
                     b"Requires-External: other", b"Provides-Extra: other", b"Dynamic: Requires-Dist",
                     b" Name: other", b"Version: 0.5.1.dev1", b"Name: thinkrelay",
                     b"name: thinkrelay", b"Requires-Python: >=3.12", b"Metadata-Version: 2.4",
                     b"Classifier: repeated\nClassifier: repeated", b"X-Command: other"):
            with self.subTest(line=line):
                self.invalid(make_wheel(files={name: line + b"\n" + raw}))
        for old, new in ((b"thinkrelay", b"thinkrelayx"), (b"0.5.1.dev1", b"0.5.1"),
                         (b">=3.12", b">=3.11"), (b"2.4", b"99.0"),
                         (b"Requires-Python: >=3.12\n", b""), (b"Metadata-Version: 2.4\n", b"")):
            self.invalid(make_wheel(files={name: raw.replace(old, new)}))

    def test_wheel_tag_and_entry_points(self):
        raw = _contents()[_PREFIX + "WHEEL"]
        for changed in (raw.replace(b"1.0", b"1.1"), raw.replace(b"true", b"false"),
                        raw.replace(b"py3-none-any", b"py3-none-linux"),
                        b"Tag: py3-none-any\n" + raw, raw + b"extra"):
            self.invalid(make_wheel(files={_PREFIX + "WHEEL": changed}))
        entry = _contents()[_PREFIX + "entry_points.txt"]
        for changed in (entry + entry, entry.replace(b"cli", b"hub"), entry + b"other = a:b",
                        entry.replace(b"thinkrelay =", b"other ="), b""):
            self.invalid(make_wheel(files={_PREFIX + "entry_points.txt": changed}))
        self.invalid(make_wheel(files={_PREFIX + "top_level.txt": b"other\n"}))

    def test_record_exact_coverage_hashes_sizes_and_self_row(self):
        items = _contents()
        record = _record(items)
        first, rest = record.split(b"\n", 1)
        for changed in (rest, first + b"\n" + record, record + b"\n", record.replace(b",,", b",,0"),
                        record.replace(b"sha256=", b"sha512=", 1), record.replace(b",0\n", b",00\n"),
                        record.replace(b"__init__", b"__test__"), record.replace(b",0\n", b",1\n")):
            self.invalid(_archive({**items, _PREFIX + "RECORD": changed}))
        items["thinkrelay/cli.py"] = b"x" * len(items["thinkrelay/cli.py"])
        self.invalid(_archive({**items, _PREFIX + "RECORD": record}))

    def test_modes_and_duplicate_names(self):
        for mode in (stat.S_IFLNK | 0o644, stat.S_IFIFO | 0o644, stat.S_IFDIR | 0o644,
                     stat.S_IFREG | 0o755, stat.S_IFREG | 0o666, stat.S_IFREG | 0o4644):
            self.invalid(_wheel(_contents(), mode=mode))
        self.invalid(make_wheel().replace(b"thinkrelay/hub.py", b"thinkrelay/cli.py"))

    def test_size_caps_and_invalid_types(self):
        for bad in (None, "", bytearray(make_wheel()), [], b"", b"x" * (8 * 1024**2 + 1)):
            self.invalid(bad)
        self.invalid(make_wheel(files={"thinkrelay/large.py": b"x" * (8 * 1024**2)}))
        additions = {f"thinkrelay/m{i}.py": b"" for i in range(246)}
        self.assertEqual(len(inspect_wheel(make_wheel(files=additions))[1]), 256)
        additions["thinkrelay/extra.py"] = b""
        self.invalid(make_wheel(files=additions))

    def test_zip32_envelope_headers_and_boundaries(self):
        raw = make_wheel()
        for changed in (b"junk" + raw, raw + b"junk", raw[:-1], raw[:100], raw + raw,
                        raw.replace(b"thinkrelay/hub.py", b"thinkrelay/zzz.py", 1)):
            self.invalid(changed)
        central = raw.index(b"PK\x01\x02")
        end = len(raw) - 22
        for offset in (0, 4, 6, 8, 14, 18, 22, 26, 28, 30, 30 + len("thinkrelay/__init__.py"),
                       central, central + 4, central + 6, central + 8, central + 10,
                       central + 16, central + 20, central + 24, central + 28, central + 30,
                       central + 32, central + 34, central + 36, central + 38, central + 42,
                       end, end + 4, end + 6, end + 8, end + 10, end + 12, end + 16, end + 20):
            with self.subTest(offset=offset):
                mutated = bytearray(raw)
                mutated[offset] ^= 1
                self.invalid(bytes(mutated))

    def test_even_matching_headers_must_describe_actual_stream(self):
        raw = make_wheel(files={"thinkrelay/__init__.py": b"z" * 50000})
        central = raw.index(b"PK\x01\x02")
        for field, fmt, value in ((4, "H", 45), (6, "H", 1), (6, "H", 8), (8, "H", 12),
                                  (14, "I", 0), (18, "I", 0xFFFFFFFF), (22, "I", 1),
                                  (22, "I", 50001), (22, "I", 0xFFFFFFFF)):
            with self.subTest(field=field, value=value):
                mutated = bytearray(raw)
                for place in (field, central + field + 2):
                    struct.pack_into("<" + fmt, mutated, place, value)
                self.invalid(bytes(mutated))
