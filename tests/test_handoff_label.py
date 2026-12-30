"""Status labels are display-only and must never echo untrusted input."""

import unittest

from thinkrelay.handoff import handoff_label

FIXED = {
    "pending": "Hubの受領待ち",
    "taking_request": "Hubの受領確認待ち",
    "answered": "返信あり・回収待ち",
    "taking_reply": "返信の受領確認待ち",
    "collected": "回収済み",
    "stop_requested": "停止連絡の受領待ち",
    "taking_stop": "停止連絡の確認待ち",
    "stop_received": "停止連絡を受領",
}
RECEIVED = {
    None: "受領済み・進行状況未確認",
    "approval_wait": "本人の承認待ち",
    "working": "作業中",
}
EXPIRED = "開始期限経過・返信未着"
BAD = ("", "SECRET_X", 0, 987654, ["SECRET_X"], {})


class HandoffLabelTest(unittest.TestCase):
    def check(self, want, state, **kw):
        with self.subTest(state=state, **kw):
            self.assertEqual(handoff_label(state, **kw), want)

    def reject(self, state, **kw):
        with self.subTest(state=state, **kw):
            with self.assertRaises(ValueError) as cm:
                handoff_label(state, **kw)
            for leak in ("SECRET_X", "987654"):
                self.assertNotIn(leak, str(cm.exception))

    def test_fixed_states(self):
        for state, want in FIXED.items():
            self.check(want, state)
            for act in RECEIVED:
                for exp in (False, True):
                    self.check(want, state, activity=act, expired=exp)

    def test_received(self):
        self.check(RECEIVED[None], "received")
        for act, want in RECEIVED.items():
            self.check(want, "received", activity=act, expired=False)
            self.check(EXPIRED, "received", activity=act, expired=True)

    def test_bad_state(self):
        for bad in BAD + (None, "PENDING"):
            self.reject(bad)
            self.reject(bad, activity="working", expired=True)

    def test_bad_options(self):
        for state in (*FIXED, "received"):
            for bad in BAD + (False,):
                for exp in (False, True):
                    self.reject(state, activity=bad, expired=exp)
            for bad in BAD + (1, None):
                for act in RECEIVED:
                    self.reject(state, activity=act, expired=bad)

    def test_activity_and_expiry_are_keyword_only(self):
        with self.assertRaises(TypeError):
            handoff_label("received", "working")
        with self.assertRaises(TypeError):
            handoff_label("received", None, False)
