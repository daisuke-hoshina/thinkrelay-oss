import traceback
import unittest
from thinkrelay.worker_stop import stop_action

R = "reconcile_first"
CASES = (
    ("ended", "skip_ended", "skip_ended"),
    ("not_started", "skip_unstarted", R),
    ("running", "stop_once", "await_exit"),
    ("unknown", R, R),
    ("absent", R, R),
)
MARK = "SECRET_7f3a"


class StrSub(str):
    pass


class Marked:
    def __repr__(self):
        return MARK


class StopActionTest(unittest.TestCase):
    def rejects(self, state, sent):
        with self.subTest(state=state, sent=sent):
            with self.assertRaises(ValueError) as cm:
                stop_action(state=state, stop_sent=sent)
            e = cm.exception
            text = repr(e.args) + "".join(traceback.format_exception(e))
            self.assertNotIn(MARK, text)

    def test_all_ten(self):
        for state, first, again in CASES:
            for sent, want in ((False, first), (True, again)):
                with self.subTest(state=state, sent=sent):
                    got = stop_action(state=state, stop_sent=sent)
                    self.assertEqual(got, want)

    def test_bad_state_type(self):
        for bad in (None, True, 1, b"running", ["running"], [MARK],
                    Marked(), StrSub("running"), StrSub(MARK)):
            for sent in (False, True):
                self.rejects(bad, sent)

    def test_bad_state_value(self):
        for bad in ("", "ENDED", "ended ", "stopped", MARK):
            for sent in (False, True):
                self.rejects(bad, sent)

    def test_bad_stop_sent(self):
        for state, *_ in CASES:
            for bad in (None, 0, 1, "True", [], MARK, Marked()):
                self.rejects(state, bad)

    def test_both_bad(self):
        self.rejects(MARK, Marked())

    def test_keyword_only(self):
        with self.assertRaises(TypeError):
            stop_action("running", False)


if __name__ == "__main__":
    unittest.main()
