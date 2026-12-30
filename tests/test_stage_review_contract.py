"""stage_review_payload / stage_review_receipt の独立契約テスト(合成入力のみ)。"""

import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from thinkrelay.stage_review_payload import make_payload  # noqa: E402
from thinkrelay.stage_review_receipt import verify_review  # noqa: E402


LIMIT = 61440
BASE = "0123456789abcdef0123456789abcdef01234567"
TARGET = "b" * 40
PAYLOAD_SHA = "c" * 64
SESSION_SHA = "d" * 64


class StrSub(str):
    pass


class IntSub(int):
    pass


class DictSub(dict):
    pass


class ListSub(list):
    pass


BAD_IDS = (
    "", "A", "Req", "1a", "-a", "_a", "a.b", "a b", "a/b", " a", "a ",
    "a\n", "\na", "a\x00", "\u3042", "a\u00e9", "a" * 49,
)
GOOD_IDS = ("a", "a0_-", "a--", "a" * 48)


def bad_hex(size):
    return (
        "",
        "a" * (size - 1),
        "a" * (size + 1),
        "A" * size,
        "g" * size,
        "a" * size + "\n",
        "a" * (size - 1) + "\n",
        " " + "a" * (size - 1),
        "0x" + "a" * (size - 2),
        "\uff11" * size,
    )


def non_strings(valid):
    """文字列欄に入れてはならない値。最後は値が等しい str の派生型。"""
    return (
        None, True, False, 0, 1, 1.5, b"a", [], ["a"], {}, (), StrSub(valid),
    )


def make_spec(**changes):
    spec = {
        "request_id": "req-1",
        "base": BASE,
        "target": TARGET,
        "criteria": "check the contract",
        "paths": ["src/a.py", "b.txt"],
        "checks_passed": True,
    }
    spec.update(changes)
    return spec


def make_files():
    return {"src/a.py": "print('x')\n", "b.txt": ""}


def single(path, text="x"):
    return make_spec(paths=[path]), {path: text}


def canonical(spec, files):
    body = {key: value for key, value in spec.items() if key != "paths"}
    body["files"] = files
    return json.dumps(
        body, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def make_expected(**changes):
    expected = {
        "request_id": "req-1",
        "run_id": "run-1",
        "base": BASE,
        "target": TARGET,
        "payload_sha256": PAYLOAD_SHA,
        "model": "model-a.1_x",
        "effort": "high",
    }
    expected.update(changes)
    return expected


def make_evidence(**changes):
    evidence = make_expected()
    evidence.update(
        vendor="OpenAI",
        session_sha256=SESSION_SHA,
        observation="thread",
        tool_uses=0,
        verdict="accept",
    )
    evidence.update(changes)
    return evidence


def reverse_dict(value):
    return dict(reversed(list(value.items())))


class PayloadTests(unittest.TestCase):
    def assert_payload(self, spec, files):
        result = make_payload(spec, files)
        self.assertIs(type(result), bytes)
        self.assertEqual(result, canonical(spec, files))
        return result

    def assert_rejected(self, spec, files):
        self.assertIsNone(make_payload(spec, files))

    def test_exact_bytes(self):
        spec = make_spec(criteria="\u5be9\u67fb", paths=["a.txt"])
        files = {"a.txt": "\u3042\"\n\U0001f600"}
        want = (
            '{"base":"' + BASE + '","checks_passed":true,'
            '"criteria":"\u5be9\u67fb",'
            '"files":{"a.txt":"\u3042\\"\\n\U0001f600"},'
            '"request_id":"req-1","target":"' + TARGET + '"}'
        ).encode("utf-8")
        self.assertEqual(self.assert_payload(spec, files), want)

    def test_output_has_files_and_no_paths(self):
        decoded = json.loads(self.assert_payload(make_spec(), make_files()))
        self.assertEqual(
            set(decoded),
            {"request_id", "base", "target", "criteria", "checks_passed",
             "files"},
        )
        self.assertIs(decoded["checks_passed"], True)
        self.assertEqual(decoded["files"], make_files())

    def test_order_does_not_change_output(self):
        want = self.assert_payload(make_spec(), make_files())
        spec = reverse_dict(make_spec(paths=["b.txt", "src/a.py"]))
        files = reverse_dict(make_files())
        self.assertEqual(make_payload(spec, files), want)
        self.assertEqual(make_payload(spec, files), want)

    def test_spec_keys_are_exact(self):
        for key in make_spec():
            with self.subTest(missing=key):
                spec = make_spec()
                del spec[key]
                self.assert_rejected(spec, make_files())
            with self.subTest(renamed=key):
                spec = make_spec()
                spec[key + "_"] = spec.pop(key)
                self.assert_rejected(spec, make_files())
            with self.subTest(key_subclass=key):
                spec = make_spec()
                value = spec.pop(key)
                spec[StrSub(key)] = value
                self.assert_rejected(spec, make_files())
        for extra in ("files", "note", 1, None):
            with self.subTest(extra=extra):
                spec = make_spec()
                spec[extra] = "x"
                self.assert_rejected(spec, make_files())

    def test_argument_types(self):
        for value in (None, True, 0, "x", b"x", [], (), {},
                      DictSub(make_spec())):
            with self.subTest(spec=repr(value)):
                self.assert_rejected(value, make_files())
        for value in (None, True, 0, "x", b"x", [], (), {},
                      list(make_files()), DictSub(make_files())):
            with self.subTest(files=repr(value)):
                self.assert_rejected(make_spec(), value)

    def test_request_id(self):
        for value in GOOD_IDS:
            with self.subTest(good=value):
                self.assert_payload(make_spec(request_id=value), make_files())
        for value in BAD_IDS + non_strings("req-1"):
            with self.subTest(bad=repr(value)):
                self.assert_rejected(make_spec(request_id=value), make_files())

    def test_base_and_target(self):
        for key, valid in (("base", BASE), ("target", TARGET)):
            for value in bad_hex(40) + non_strings(valid):
                with self.subTest(key=key, bad=repr(value)):
                    self.assert_rejected(
                        make_spec(**{key: value}), make_files())
        self.assert_rejected(make_spec(target=BASE), make_files())

    def test_criteria(self):
        for value in ("x", " x ", "\u5be9\u67fb\n\u6761\u4ef6"):
            with self.subTest(good=value):
                self.assert_payload(make_spec(criteria=value), make_files())
        bad = ("", " ", " \t\r\n", "a\x00b", "\ud800", "a\udfff")
        for value in bad + non_strings("x"):
            with self.subTest(bad=repr(value)):
                self.assert_rejected(make_spec(criteria=value), make_files())

    def test_checks_must_be_true(self):
        for value in (False, None, 1, 0, 1.0, "true", "True", [], [True], {},
                      IntSub(1)):
            with self.subTest(value=repr(value)):
                self.assert_rejected(
                    make_spec(checks_passed=value), make_files())

    def test_paths_container(self):
        names = list(make_files())
        for value in (None, True, 1, "b.txt", b"b.txt", {}, tuple(names),
                      set(names), dict.fromkeys(names), ListSub(names)):
            with self.subTest(value=repr(value)):
                self.assert_rejected(make_spec(paths=value), make_files())

    def test_path_element_types(self):
        for value in (None, True, 1, 1.5, b"a.txt", [], ["a.txt"], {}, (),
                      StrSub("a.txt")):
            with self.subTest(value=repr(value)):
                self.assert_rejected(
                    make_spec(paths=[value]), {"a.txt": "x"})
        for value in (None, True, 1, b"a.txt", ()):
            with self.subTest(same_key=repr(value)):
                self.assert_rejected(make_spec(paths=[value]), {value: "x"})

    def test_path_count_and_duplicates(self):
        for count, allowed in ((0, False), (1, True), (64, True), (65, False)):
            with self.subTest(count=count):
                names = ["f%d" % index for index in range(count)]
                spec = make_spec(paths=names)
                files = {name: "" for name in names}
                if allowed:
                    self.assert_payload(spec, files)
                else:
                    self.assert_rejected(spec, files)
        self.assert_rejected(
            make_spec(paths=["a.txt", "a.txt"]), {"a.txt": "x"})
        self.assert_rejected(
            make_spec(paths=["a.txt", "b.txt", "a.txt"]),
            {"a.txt": "x", "b.txt": "y"})

    def test_path_syntax(self):
        good = ("a", "A", "0", "_", "__init__.py", "a.-_", "src/A-1/b_2.py",
                "a..b")
        for value in good:
            with self.subTest(good=value):
                self.assert_payload(*single(value))
        bad = ("", "/", "/a", "a/", "a//b", ".", "..", "./a", "../a",
               "a/../b", "a/./b", ".git", "a/.git", "-a", "a/-b", "a b",
               " a", "a\\b", "C:\\a", "a:b", "a*", "~a", "a\n", "a\n/b",
               "a\x00", "\u3042", "a/\u3042", "a\ud800")
        for value in bad:
            with self.subTest(bad=repr(value)):
                self.assert_rejected(*single(value))

    def test_path_length_boundaries(self):
        # 7*127 + 100 + 27 文字と区切り 8 文字で合計 1024 文字。
        head = ["a" * 127] * 7 + ["a" * 100]
        total_ok = "/".join(head + ["a" * 27])
        total_over = "/".join(head + ["a" * 28])
        self.assertEqual(len(total_ok), 1024)
        self.assertEqual(len(total_over), 1025)
        good = {
            "part127": "a" * 127,
            "parts32": "/".join(["a"] * 32),
            "total1024": total_ok,
        }
        bad = {
            "part128": "a" * 128,
            "last_part128": "b/" + "a" * 128,
            "parts33": "/".join(["a"] * 33),
            "total1025": total_over,
        }
        for label, value in good.items():
            with self.subTest(good=label):
                self.assert_payload(*single(value))
        for label, value in bad.items():
            with self.subTest(bad=label):
                self.assert_rejected(*single(value))

    def test_files_match_paths(self):
        extra = make_files()
        extra["extra.txt"] = "x"
        missing = make_files()
        del missing["b.txt"]
        renamed = make_files()
        renamed["c.txt"] = renamed.pop("b.txt")
        non_string = make_files()
        non_string[1] = "x"
        subclass_key = {"src/a.py": "x", StrSub("b.txt"): "y"}
        for label, files in (
            ("extra", extra), ("missing", missing), ("renamed", renamed),
            ("non_string", non_string), ("subclass_key", subclass_key),
        ):
            with self.subTest(case=label):
                self.assert_rejected(make_spec(), files)

    def test_file_values(self):
        for value in ("", " ", "\n", "\u3042", "\U0001f600", "\x01"):
            with self.subTest(good=repr(value)):
                self.assert_payload(*single("a.txt", value))
        bad = ("\x00", "a\x00b", "\ud800", "a\udfff", "\ud83d\ude00")
        for value in bad + non_strings("x"):
            with self.subTest(bad=repr(value)):
                self.assert_rejected(*single("a.txt", value))

    def test_utf8_size_boundary(self):
        spec, files = single("a.txt", "")
        room = LIMIT - len(canonical(spec, files))
        count, rest = divmod(room, 3)
        files["a.txt"] = "\u3042" * count + "x" * rest
        result = self.assert_payload(spec, files)
        self.assertEqual(len(result), LIMIT)
        files["a.txt"] += "x"
        self.assertEqual(len(canonical(spec, files)), LIMIT + 1)
        self.assertLess(len(files["a.txt"]), LIMIT)
        self.assertIsNone(make_payload(spec, files))

    def test_size_counts_json_escapes_and_criteria(self):
        spec, files = single("a.txt", "")
        room = LIMIT - len(canonical(spec, files))
        files["a.txt"] = "\n" * (room // 2) + "x" * (room % 2)
        self.assertEqual(len(self.assert_payload(spec, files)), LIMIT)
        files["a.txt"] += "\n"
        self.assertIsNone(make_payload(spec, files))

        spec, files = single("a.txt", "")
        room = LIMIT - len(canonical(spec, files))
        spec["criteria"] += "x" * room
        self.assertEqual(len(self.assert_payload(spec, files)), LIMIT)
        spec["criteria"] += "x"
        self.assertIsNone(make_payload(spec, files))

    def test_inputs_are_unchanged(self):
        extra = make_files()
        extra["extra.txt"] = "x"
        cases = (
            ("accepted", make_spec(), make_files(), True),
            ("unchecked", make_spec(checks_passed=False), make_files(), False),
            ("extra_file", make_spec(), extra, False),
            ("too_large", make_spec(),
             {"src/a.py": "x" * LIMIT, "b.txt": ""}, False),
        )
        for label, spec, files, accepted in cases:
            with self.subTest(case=label):
                before = copy.deepcopy((spec, files))
                before_repr = repr((spec, files))
                result = make_payload(spec, files)
                self.assertEqual(result is not None, accepted)
                self.assertEqual((spec, files), before)
                self.assertTrue(repr((spec, files)) == before_repr)


class ReceiptTests(unittest.TestCase):
    def assert_rejected(self, expected, evidence):
        self.assertIsNone(verify_review(expected, evidence))

    def assert_verdict(self, expected, evidence, verdict):
        result = verify_review(expected, evidence)
        self.assertIs(type(result), str)
        self.assertEqual(result, verdict)

    def test_both_verdicts(self):
        for verdict in ("accept", "reject"):
            with self.subTest(verdict=verdict):
                evidence = make_evidence(verdict=verdict)
                self.assert_verdict(make_expected(), evidence, verdict)
                self.assert_verdict(
                    reverse_dict(make_expected()),
                    reverse_dict(evidence), verdict)

    def test_mismatch_of_each_bound_field(self):
        other = {
            "request_id": "req-2",
            "run_id": "run-2",
            "base": "e" * 40,
            "target": "f" * 40,
            "payload_sha256": "e" * 64,
            "model": "model-b",
            "effort": "low",
        }
        self.assertEqual(set(other), set(make_expected()))
        for key, value in other.items():
            for verdict in ("accept", "reject"):
                with self.subTest(key=key, verdict=verdict):
                    self.assert_rejected(
                        make_expected(),
                        make_evidence(**{key: value, "verdict": verdict}))
            with self.subTest(both_changed=key):
                self.assert_verdict(
                    make_expected(**{key: value}),
                    make_evidence(**{key: value}), "accept")
        self.assert_rejected(
            make_expected(), make_evidence(base=TARGET, target=BASE))

    def test_vendor(self):
        for value in ("openai", "OPENAI", "OpenAI ", "OpenAI\n", "Anthropic",
                      "") + non_strings("OpenAI"):
            with self.subTest(value=repr(value)):
                self.assert_rejected(
                    make_expected(), make_evidence(vendor=value))

    def test_observation(self):
        for value in ("", "Thread", "thread\n", "unavailable", "agent_report",
                      "execution_record") + non_strings("thread"):
            with self.subTest(value=repr(value)):
                self.assert_rejected(
                    make_expected(), make_evidence(observation=value))

    def test_tool_uses(self):
        for value in (1, 2, -1, False, True, 0.0, -0.0, None, "0", "", b"0",
                      [], {}, (), IntSub(0)):
            with self.subTest(value=repr(value)):
                self.assert_rejected(
                    make_expected(), make_evidence(tool_uses=value))

    def test_verdict_values(self):
        for value in ("", "ACCEPT", "Accept", "accept ", "accept\n",
                      "accepted", "approve", "hold") + non_strings("accept"):
            with self.subTest(value=repr(value)):
                self.assert_rejected(
                    make_expected(), make_evidence(verdict=value))

    def test_session_hash(self):
        for value in bad_hex(64) + non_strings(SESSION_SHA):
            with self.subTest(value=repr(value)):
                self.assert_rejected(
                    make_expected(), make_evidence(session_sha256=value))
        self.assert_verdict(
            make_expected(), make_evidence(session_sha256="0" * 64), "accept")

    def test_matching_but_invalid_values(self):
        bad = {
            "request_id": BAD_IDS,
            "run_id": BAD_IDS,
            "base": bad_hex(40),
            "target": bad_hex(40),
            "payload_sha256": bad_hex(64),
            "model": ("", "Model", "1m", "-m", ".m", "_m", "a b", "a/b",
                      "m\n", "m\x00", "\u3042", "a" * 65),
            "effort": ("", "High", "HIGH", "high\n", "max", "minimal",
                       "none", "unknown"),
        }
        self.assertEqual(set(bad), set(make_expected()))
        for key, values in bad.items():
            for value in values + non_strings(make_expected()[key]):
                with self.subTest(key=key, value=repr(value)):
                    self.assert_rejected(
                        make_expected(**{key: value}),
                        make_evidence(**{key: value}))
        self.assert_rejected(
            make_expected(target=BASE), make_evidence(target=BASE))

    def test_type_mismatch_on_one_side(self):
        for key, valid in make_expected().items():
            for value in non_strings(valid):
                with self.subTest(key=key, value=repr(value)):
                    self.assert_rejected(
                        make_expected(), make_evidence(**{key: value}))
                    self.assert_rejected(
                        make_expected(**{key: value}), make_evidence())

    def test_valid_boundaries(self):
        good = {
            "request_id": GOOD_IDS,
            "run_id": GOOD_IDS,
            "model": ("a", "a0_.-", "a" * 64),
            "effort": ("low", "medium", "high", "xhigh"),
        }
        for key, values in good.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.assert_verdict(
                        make_expected(**{key: value}),
                        make_evidence(**{key: value}), "accept")

    def check_keys(self, factory, call):
        for key in factory():
            with self.subTest(missing=key):
                value = factory()
                del value[key]
                self.assertIsNone(call(value))
            with self.subTest(renamed=key):
                value = factory()
                value[key + "_"] = value.pop(key)
                self.assertIsNone(call(value))
            with self.subTest(key_subclass=key):
                value = factory()
                item = value.pop(key)
                value[StrSub(key)] = item
                self.assertIsNone(call(value))
        for extra in ("reason", "text", 1, None):
            with self.subTest(extra=extra):
                value = factory()
                value[extra] = "x"
                self.assertIsNone(call(value))

    def test_expected_keys_are_exact(self):
        self.check_keys(
            make_expected, lambda value: verify_review(value, make_evidence()))

    def test_evidence_keys_are_exact(self):
        self.check_keys(
            make_evidence, lambda value: verify_review(make_expected(), value))

    def test_same_extra_or_missing_key_on_both_sides(self):
        self.assert_rejected(
            make_expected(note="x"), make_evidence(note="x"))
        for key in make_expected():
            with self.subTest(missing=key):
                expected, evidence = make_expected(), make_evidence()
                del expected[key]
                del evidence[key]
                self.assert_rejected(expected, evidence)

    def test_argument_types(self):
        common = (None, True, 0, "accept", b"accept", [], (), {})
        for value in common + (DictSub(make_expected()),
                               list(make_expected().items())):
            with self.subTest(expected=repr(value)):
                self.assert_rejected(value, make_evidence())
        for value in common + (DictSub(make_evidence()),
                               list(make_evidence().items())):
            with self.subTest(evidence=repr(value)):
                self.assert_rejected(make_expected(), value)

    def test_inputs_are_unchanged(self):
        cases = (
            ("accept", make_evidence(), "accept"),
            ("reject", make_evidence(verdict="reject"), "reject"),
            ("tool_used", make_evidence(tool_uses=1), None),
            ("other_id", make_evidence(run_id="run-2"), None),
            ("extra_key", make_evidence(note=["x"]), None),
        )
        for label, evidence, want in cases:
            with self.subTest(case=label):
                expected = make_expected()
                before = copy.deepcopy((expected, evidence))
                before_repr = repr((expected, evidence))
                self.assertEqual(verify_review(expected, evidence), want)
                self.assertEqual((expected, evidence), before)
                self.assertEqual(repr((expected, evidence)), before_repr)


if __name__ == "__main__":
    unittest.main()
