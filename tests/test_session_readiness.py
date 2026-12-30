import unittest

from thinkrelay.session_readiness import assess_session

BASE = dict(project_match=False, stopped=True, outstanding=1,
            connection="missing", listener="inactive", tp_approval=False)


class Text(str):
    pass


class Count(int):
    pass


class SessionReadinessTest(unittest.TestCase):
    def test_priority_and_codes(self):
        state = dict(BASE)
        for key, value, want in [
            ("project_match", False, "project_mismatch"),
            ("project_match", True, "project_stopped"),
            ("stopped", False, "reconcile_first"),
            ("outstanding", 0, "start_hub"),
            ("connection", "joining", "finish_pairing"),
            ("connection", "ended", "reconnect"),
            ("connection", "unknown", "unverified"),
            ("connection", "paired", "unverified"),
            ("listener", "unknown", "unverified"),
            ("listener", "legacy_wait", "approval_not_enabled"),
            ("tp_approval", True, "switching"),
            ("listener", "idle", "check_listener"),
            ("listener", "waiting", "ready_for_approval"),
            ("outstanding", 1, "reconcile_first"),
            ("outstanding", 2, "reconcile_first"),
            ("connection", "ended", "reconcile_first"),
            ("stopped", True, "project_stopped"),
        ]:
            state[key] = value
            with self.subTest(key=key, value=value):
                self.assertEqual(assess_session(**state), want)

    def test_invalid_input(self):
        flag = [0, 1, None, "SECRET", ["SECRET"]]
        word = [None, True, "", "SECRET", "PAIRED", ["SECRET"]]
        bad = dict(
            project_match=flag, stopped=flag, tp_approval=flag,
            connection=word + ["waiting", Text("paired")],
            listener=word + ["paired", Text("waiting")],
            outstanding=[-1, -987654, True, False, 1.0, None, "SECRET",
                         ["SECRET"], Count(1)])
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    with self.assertRaises(ValueError) as caught:
                        assess_session(**{**BASE, key: value})
                    self.assertNotRegex(repr(caught.exception), "SECRET|987654")

    def test_no_implicit_defaults_or_positional_arguments(self):
        for key in BASE:
            with self.subTest(key=key), self.assertRaises(TypeError):
                assess_session(**{k: v for k, v in BASE.items() if k != key})
        with self.assertRaises(TypeError):
            assess_session(*BASE.values())
        with self.assertRaises(TypeError):
            assess_session(**BASE, authorized=True)


if __name__ == "__main__":
    unittest.main()
