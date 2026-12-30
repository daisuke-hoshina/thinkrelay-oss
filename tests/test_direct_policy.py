import unittest
from itertools import product

from thinkrelay.direct_policy import direct_action

FIELDS = ("kind", "state", "scope", "conflict")
NAMES = dict(
    L="local_answer", A="already_closed", Q="request_stop",
    R="stop_recorded", C="reconcile_first", V="review_required",
    N="notify_change",
)
COLUMNS = tuple(product(
    ("open", "stopping", "closed"),
    ("same", "expanded", "unknown"),
    (False, True),
))
# COLUMNS順、空白はstate区切り
TABLE = {
    "progress": "LLLLLL LLLLLL LLLLLL",
    "change": "NCVCVC CCCCCC AAAAAA",
    "stop": "QQQQQQ RRRRRR AAAAAA",
    "resume": "VCVCVC VCVCVC AAAAAA",
}
MARK = "LEAK-7f3a"


class Sub(str):
    pass


def call(*values):
    return direct_action(**dict(zip(FIELDS, values)))


class DirectActionTest(unittest.TestCase):
    def test_all_72(self):
        self.assertEqual(len(TABLE) * len(COLUMNS), 72)
        for kind, row in TABLE.items():
            codes = row.replace(" ", "")
            for rest, code in zip(COLUMNS, codes, strict=True):
                with self.subTest(kind=kind, rest=rest):
                    self.assertEqual(call(kind, *rest), NAMES[code])

    def test_priority(self):
        for *case, code in (
            ("progress", "closed", "same", True, "L"),
            ("stop", "closed", "same", True, "A"),
            ("stop", "open", "same", True, "Q"),
            ("stop", "stopping", "same", True, "R"),
            ("resume", "stopping", "same", True, "C"),
            ("resume", "stopping", "same", False, "V"),
            ("change", "stopping", "same", False, "C"),
        ):
            self.assertEqual(call(*case), NAMES[code], case)

    def test_invalid(self):
        bad = (None, 0, 1, "", "Open", MARK, Sub(MARK),
               MARK.encode(), [MARK], {MARK: 1})
        for kind, rest, i in product(TABLE, COLUMNS, range(4)):
            case = [kind, *rest]
            for value in (*bad, Sub(case[i])):
                case[i] = value
                with self.subTest(field=FIELDS[i], case=tuple(case)):
                    with self.assertRaises(ValueError) as cm:
                        call(*case)
                    self.assertNotIn(MARK, repr(cm.exception))
