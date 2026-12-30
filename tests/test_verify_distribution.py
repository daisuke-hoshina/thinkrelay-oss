"""Compare private source exports with non-executable synthetic release inputs."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from thinkrelay import installer, release_store as store
from test_wheel_package import make_wheel

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "examples"), *sys.path]):
    import verify_distribution as check


class VerifyDistribution(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.code = self.root / "src/thinkrelay"
        self.code.mkdir(parents=True)
        self.wheel = self.root / "private.whl"
        self.bundle = self.root / "private.pyz"
        (self.root / "README.md").write_bytes(b"Example\n")
        (self.root / "pyproject.toml").write_text("""
[project]
name = "thinkrelay"
description = "Test"
version = "0.5.1.dev1"
requires-python = ">=3.12"
dependencies = []
classifiers = ["Private :: Do Not Upload"]
readme = "README.md"
scripts = {thinkrelay = "thinkrelay.cli:main"}
""")
        entries = {"thinkrelay/" + name + ".py": b"raise AssertionError('do not import')\n"
                   for name in store.REQUIRED}
        for path, data in installer._sources():
            entries["thinkrelay/" + Path(path).name] = data
        entries["thinkrelay-0.5.1.dev1.dist-info/METADATA"] = (
            b"Metadata-Version: 2.4\nName: thinkrelay\nVersion: 0.5.1.dev1\nRequires-Python: >=3.12\n"
            b"Summary: Test\nDescription-Content-Type: text/markdown\n"
            b"Classifier: Private :: Do Not Upload\n\nExample\n")
        for name, data in entries.items():
            if name.endswith(".py"):
                (self.root / "src" / name).write_bytes(data)
        wheel = make_wheel(files=entries)
        self.wheel.write_bytes(wheel)
        self.bundle.write_bytes(installer._archive(embedded=wheel))

    def run_check(self, reason=None, *, wheel=None, bundle=None):
        out = StringIO()
        with redirect_stdout(out):
            code = check.main([str(self.root), str(self.wheel), wheel or store.digest(self.wheel.read_bytes()),
                               str(self.bundle), bundle or store.digest(self.bundle.read_bytes())])
        self.assertNotIn(str(self.root), out.getvalue())
        result = json.loads(out.getvalue())
        if reason:
            self.assertEqual(code, 2)
            self.assertEqual(result, dict(status="hold", reason=reason))
        else:
            self.assertEqual(code, 0)
            self.assertEqual(result["status"], "matched")
            self.assertFalse(result["publication_authorized"])
            self.assertEqual(result["modules"], len(list(self.code.iterdir())))

    def test_matching_input_without_importing_it(self):
        self.run_check()

    def test_public_beta_matches_license_source_and_rejects_other_terms(self):
        version = "1.0.0b1"
        config = self.root / "pyproject.toml"
        config.write_text(config.read_text().replace("0.5.1.dev1", version).replace(
            'classifiers = ["Private :: Do Not Upload"]',
            'classifiers = []\nlicense = "Apache-2.0"\nlicense-files = ["LICENSE"]'))
        license_file = self.root / "LICENSE"
        license_file.write_bytes((Path(__file__).parents[1] / "LICENSE").read_bytes())
        entries = {"thinkrelay/" + f.name: f.read_bytes() for f in self.code.iterdir()}
        entries[f"thinkrelay-{version}.dist-info/METADATA"] = (
            b"Metadata-Version: 2.4\nName: thinkrelay\nVersion: 1.0.0b1\nRequires-Python: >=3.12\n"
            b"Summary: Test\nDescription-Content-Type: text/markdown\n"
            b"License-Expression: Apache-2.0\nLicense-File: LICENSE\n\nExample\n")
        wheel = make_wheel(version, files=entries)
        self.wheel.write_bytes(wheel)
        self.bundle.write_bytes(installer._archive(embedded=wheel))
        self.run_check()
        license_file.write_bytes(b"changed")
        self.run_check("license_mismatch")

    def test_both_digests_and_bundle_contents_are_checked(self):
        self.run_check("wheel_digest_mismatch", wheel="0" * 64)
        self.run_check("installer_digest_mismatch", bundle="0" * 64)
        self.bundle.write_bytes(installer._archive(embedded=b"different"))
        self.run_check("bundle_mismatch")

    def test_wrong_source_and_extra_files(self):
        path = self.code / "cli.py"
        path.write_bytes(b"other")
        self.run_check("module_content_mismatch")
        (self.code / "extra.py").write_bytes(b"")
        self.run_check("module_set_mismatch")
        (self.code / "private.txt").write_bytes(b"")
        self.run_check("unexpected_source_entry")

    def test_same_version_different_readme_or_declaration(self):
        (self.root / "README.md").write_bytes(b"changed")
        self.run_check("readme_mismatch")
        path = self.root / "pyproject.toml"
        path.write_text(path.read_text().replace("dependencies = []", 'dependencies = ["other"]'))
        self.run_check("project_mismatch")

    def test_unreadable_inputs_are_not_copied_to_the_report(self):
        self.wheel = self.root / "private-missing.whl"
        self.run_check("unverified_input", wheel="1" * 64)
