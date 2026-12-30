"""Offline CLI and generated guide. No model or pre-existing preferences."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from thinkrelay import startup
from thinkrelay.hub_prompt import select_language, startup_prompt


class Startup(unittest.TestCase):
    def test_preserve_language_priority_without_accepting_arbitrary_text(self):
        self.assertEqual(select_language(explicit="en", saved="ja"), "en")
        self.assertEqual(select_language(saved="JA-JP", conversation="en"), "ja")
        self.assertEqual(select_language(saved=[], conversation="ja", locale="en"), "ja")
        self.assertEqual(select_language(saved="ja_JP.UTF-8"), "ja")
        self.assertEqual(select_language(conversation="zh", locale="JA"), "ja")
        self.assertEqual(select_language(conversation="en_US", locale="ja"), "en")
        for unknown in ("ja-", "aja", "ja\n", "ja_JP/secret", "ja__JP", 12, {}, None):
            with self.subTest(unknown=unknown):
                self.assertEqual(select_language(saved=unknown), "en")
        for invalid in ("JA", "en-US", "ja\n", "fr", "", 1, []):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    select_language(explicit=invalid)
                with self.assertRaises(ValueError):
                    startup_prompt(invalid)

    def test_prompt_needs_no_project_and_reads_no_stdin(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sources = Path(__file__).resolve().parents[1] / "src"

            def run(*args, status=0, **prefs):
                env = dict(HOME=str(root), LANG="en_US.UTF-8", PYTHONPATH=str(sources), **prefs)
                result = subprocess.run([sys.executable, "-BPS", "-m", "thinkrelay",
                                         "hub", "prompt", *args], cwd=root, capture_output=True,
                                        input=b"private transcript", env=env, timeout=8)
                self.assertEqual(result.returncode, status, result.stdout)
                self.assertNotIn(b"private", result.stdout + result.stderr)
                self.assertFalse(list(root.iterdir()))
                return result.stdout.decode()

            ja = "Hubとして受信を開始してください\n"
            en = "Start listening as the Hub.\n"
            self.assertEqual(run(), en)
            self.assertEqual(run(LC_MESSAGES="ja_JP.UTF-8"), ja)
            self.assertEqual(run(LC_ALL="en", LC_MESSAGES="ja"), en)
            self.assertEqual(run("--conversation-lang", "ja-JP"), ja)
            self.assertEqual(run("--conversation-lang", "ja", THINKRELAY_LANG="en"), en)
            self.assertEqual(run("--lang", "ja", THINKRELAY_LANG="en"), ja)
            for language, marker in (("ja", "個別に承認"), ("en", "per request")):
                text = run("--lang", language, "--tp-approval")
                self.assertEqual(len(text.splitlines()), 1)
                self.assertIn(marker, text)
                self.assertIn(text, startup.guide(explicit=language).decode())
            run("--tp-approval", "--tp-approval", status=2)
            run("--lang", "ja", "--lang", "ja", status=2)
            run("--lang", "private", status=2)

    def test_invitation_matches_local_preferences(self):
        with patch.dict(os.environ, {"THINKRELAY_LANG": "en"}, clear=True):
            self.assertIn(b"Start listening as the Hub.", startup.guide(conversation="ja"))
            self.assertIn("Hubとして受信を開始してください", startup.guide(explicit="ja").decode())
