import unittest

from thinkrelay.release_route import connection_route

MARK = "SECRET-7f3a"
# scoped: (recovery=False, recovery=True)
SCOPED = {
    "current": ("use_pinned", "use_pinned"),
    "retired": ("retired_project", "use_pinned"),
    "unbound": ("setup_required",) * 2,
    "changed": ("project_binding_changed",) * 2,
    "unknown": ("project_unverified",) * 2,
}
BLOCKED = {
    "legacy": "launcher_upgrade_required",
    "unknown": "launcher_unverified",
}
LAUNCHERS = ("scoped", *BLOCKED)


class Text(str):
    pass


BAD_TEXT = ("", "Scoped", "current ", MARK, Text(MARK), Text("unknown"),
            MARK.encode(), [MARK], {MARK: 1}, None, 1, True)
BAD_FLAG = (0, 1, 1.0, None, "True", MARK, [MARK], {MARK: 1})


def route(launcher, binding, recovery):
    return connection_route(
        launcher=launcher, binding=binding, recovery=recovery)


class ConnectionRouteTest(unittest.TestCase):
    def test_all_valid(self):
        for launcher in LAUNCHERS:
            for binding, pair in SCOPED.items():
                for recovery in (False, True):
                    args = (launcher, binding, recovery)
                    want = BLOCKED.get(launcher, pair[recovery])
                    with self.subTest(args=args):
                        self.assertEqual(route(*args), want)

    def test_priority(self):
        for names, want in (
            ("unknown unknown", "launcher_unverified"),
            ("legacy changed", "launcher_upgrade_required"),
            ("scoped unknown", "project_unverified"),
        ):
            self.assertEqual(route(*names.split(), True), want)

    def test_invalid(self):
        cases = [(bad, b, False) for bad in BAD_TEXT for b in SCOPED]
        cases += [(a, bad, True) for bad in BAD_TEXT for a in LAUNCHERS]
        cases += [(a, b, bad) for bad in BAD_FLAG
                  for a in LAUNCHERS for b in SCOPED]
        cases.append((MARK, [MARK], MARK))
        for i, args in enumerate(cases):
            with self.subTest(case=i):
                with self.assertRaises(ValueError) as caught:
                    route(*args)
                error = caught.exception
                self.assertNotIn(MARK, str(error) + repr(error))
