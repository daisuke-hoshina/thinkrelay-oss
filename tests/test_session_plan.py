import unittest
from thinkrelay.session_plan import plan_session

BASE = dict(operation="prepare", project_match=True, stopped=False,
            owner_match=True, verified=True, state="missing", outstanding=0)
CODES = {
    "missing": ("create", "no_previous_session"),
    "prepared": ("reuse_invitation",) * 2,
    "connected": ("reuse_connection",) * 2,
    "ended": ("reconnect_required", "replace_expired"),
    "unknown": ("unverified",) * 2,
}
STEPS = (
    ("outstanding", 1, "reconcile_first"),
    ("verified", False, "unverified"),
    ("owner_match", False, "owner_mismatch"),
    ("stopped", True, "project_stopped"),
    ("project_match", False, "project_mismatch"),
)
MARK = "SECRET-7391"


class Text(str):
    pass


class Num(int):
    pass


class PlanSessionTest(unittest.TestCase):
    def check(self, code, **kw):
        with self.subTest(**kw):
            self.assertEqual(plan_session(**{**BASE, **kw}), code)

    def test_valid(self):
        for state, codes in CODES.items():
            for op, code in zip(("prepare", "reconnect"), codes):
                base = dict(operation=op, state=state)
                self.check(code, **base)
                piled = dict(base)
                for key, value, code in STEPS:
                    if state == "unknown" and key == "outstanding":
                        code = "unverified"
                    piled[key] = value
                    self.check(code, **{**base, key: value})
                    self.check(code, **piled)

    def test_invalid(self):
        flag = (0, 1, None, MARK, [MARK])
        text = (MARK, None, 7391, [MARK], {MARK: 1})
        bad = {k: flag for k, v in BASE.items() if type(v) is bool}
        bad["operation"] = (*text, Text("prepare"))
        bad["state"] = (*text, Text("missing"))
        bad["outstanding"] = (-7391, True, False, 7391.0, Num(1), MARK, [MARK])
        for key, values in bad.items():
            for value in values:
                args = {**BASE, "project_match": False, key: value}
                with self.subTest(args=args):
                    with self.assertRaises(ValueError) as cm:
                        plan_session(**args)
                    self.assertNotIn("7391", repr(cm.exception))
