"""合成した TOML だけで案件の宣言と拒否時の出力を検査する。"""

import unittest

from thinkrelay.project_config import default_config, parse_config, valid_project_id
from thinkrelay.validation import Hold


class ProjectConfigTests(unittest.TestCase):
    def setUp(self):
        self.raw = default_config("alpha-1")

    def rejected(self, raw):
        with self.assertRaises(Hold) as invalid:
            parse_config(raw)
        self.assertNotIn("PRIVATE", str(invalid.exception))
        self.assertIsNone(invalid.exception.__context__)

    def test_default_and_omitted_settings(self):
        parsed = parse_config(self.raw)
        self.assertEqual(parsed["schema_version"], 1)
        self.assertEqual(parsed["project_id"], "alpha-1")
        self.assertEqual(parsed["tasks"], {})
        self.assertEqual(parsed["review"], dict(independent_session=True, separation="vendor"))
        self.assertEqual(parsed["budget"], dict(additional_cost_limit=0))
        self.assertEqual(len(parsed["roles"]), 5)
        for name in ("thinking_partner", "hub", "implementation", "test", "reviewer"):
            request = name in ("hub", "reviewer")
            self.assertEqual(parsed["roles"][name], dict(
                model="default", adapter="claude-code" if request else "codex",
                effort="high" if name in ("implementation", "reviewer") else "medium",
                minimum_observation="request" if request else "thread"))
        reduced = b"\n".join(line for line in self.raw.splitlines()
                              if not line.startswith((b"minimum_observation", b"separation")))
        self.assertEqual(parse_config(reduced), parsed)

    def test_project_id_matches_doctor_and_cannot_insert_settings(self):
        for key in ("a", "a" + "0" * 62, "id_a-1"):
            self.assertIs(valid_project_id(key), True)
            self.assertEqual(parse_config(default_config(key))["project_id"], key)
        for key in ("", "A", "a.b", "-a", "_a", "0", "a" * 64, "global", "current", "unknown",
                    'a"\n[PRIVATE]', "名前", None, False, []):
            self.assertIs(valid_project_id(key), False)
            with self.assertRaises(Hold):
                default_config(key)

    def test_task_deltas_do_not_replace_the_role_or_add_an_adapter(self):
        raw = self.raw + b"""
[tasks."build.1"]
model = "lab/large:v2"
effort = "max"
minimum_observation = "request"
[tasks.quick]
effort = "low"
"""
        config = parse_config(raw)
        self.assertEqual(config["tasks"], {
            "build.1": dict(model="lab/large:v2", effort="max", minimum_observation="request"),
            "quick": dict(effort="low"),
        })
        self.assertEqual(config["roles"], parse_config(self.raw)["roles"])
        for extra in (b'[tasks.a]\n', b'[tasks."../PRIVATE"]\neffort="low"',
                      b'[tasks.a]\nadapter="codex"', b'[tasks.a]\nminimum_observation="never"',
                      b'[tasks.a]\nkey="PRIVATE"', b'[[tasks.a]]\neffort="low"'):
            self.rejected(self.raw + extra)

    def test_vendor_checks_both_contributors_even_if_implicit(self):
        for role in (b"implementation", b"test"):
            entry = b"[roles." + role + b"]\nadapter = "
            same = self.raw.replace(entry + b'"codex"', entry + b'"claude-code"')
            self.rejected(same)
            self.rejected(same.replace(b'separation = "vendor"', b""))
            self.assertEqual(parse_config(same.replace(b'"vendor"', b'"session"'))["review"]["separation"],
                             "session")
        for bad in (b"false", b"1", b'"yes"'):
            self.rejected(self.raw.replace(b"true", bad))
        self.rejected(self.raw.replace(b'"vendor"', b'"unknown"'))

    def test_cost_requires_exact_integer_zero(self):
        for amount in (b"true", b"false", b"1", b"-1", b'"0"', b"0.0", b"nan", b"+inf", b"[]"):
            self.rejected(self.raw.replace(b"limit = 0", b"limit = " + amount))

    def test_arbitrary_commands_paths_models_or_grants_are_not_configuration(self):
        for label in (b"", b"unknown", b"/PRIVATE", b"x/../PRIVATE", b"https://PRIVATE", b"./PRIVATE",
                      b"x;PRIVATE", b"$(PRIVATE)", b"a" * 129):
            self.rejected(self.raw.replace(b'"default"', b'"' + label + b'"', 1))
        for extra in (b'command = "PRIVATE"', b'path = "PRIVATE"', b'api_key = "PRIVATE"',
                      b'[roles.PRIVATE]\nadapter="codex"', b'[grants]\nexecute=true'):
            self.rejected(self.raw + extra)
        self.rejected(self.raw.replace(b'"codex"', b'"PRIVATE"'))
        self.rejected(self.raw.replace(b'"high"', b'"auto"'))
        self.rejected(self.raw.replace(b'"thread"', b'"never"'))

    def test_invalid_syntax_missing_wrong_and_duplicate_fields(self):
        for raw in (None, "", bytearray(self.raw), b"\xff", b"", b"PRIVATE = ", self.raw * 2,
                    self.raw.replace(b"version = 1", b"version = true"),
                    self.raw.replace(b"version = 1", b"version = 2"),
                    self.raw.replace(b'"alpha-1"', b'"current"'),
                    self.raw.replace(b'model = "default"', b"", 1),
                    self.raw.replace(b"[roles.test]", b"[roles.test.extra]"),
                    self.raw + b"additional_cost_limit = 0"):
            self.rejected(raw)

    def test_size_and_nesting_are_bounded_without_parsing_comment_content(self):
        boundary = self.raw + b"#" + b"[" * (65536 - len(self.raw) - 1)
        self.assertEqual(parse_config(boundary), parse_config(self.raw))
        self.rejected(boundary + b"\n")
        self.rejected(b"PRIVATE=" + b"[" * 20000 + b"]" * 20000)
        self.rejected(b"PRIVATE." * 4000 + b"key=0")
