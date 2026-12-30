import traceback
import unittest
from thinkrelay.worker_evidence import worker_outcome

I, T, N, E, R = "implementation", "test", "not_started", "ended", "running"
S = N, E, R, "stop_requested", "unknown", "absent"
WANT = {(N, N): "none", (E, E): "ended", (E, N): "ended", (N, E): "ended"}
X = "SECRET9"

class Str(str):
    __str__ = __repr__ = lambda s: X

class Tup(tuple):
    __str__ = __repr__ = lambda s: X

class OutcomeTest(unittest.TestCase):
    def check(self, want, *ev):
        with self.subTest(ev=ev):
            self.assertEqual(worker_outcome(evidence=ev), want)

    def bad(self, *cases):
        for ev in cases:
            with self.subTest(ev=ev):
                with self.assertRaises(ValueError) as c:
                    worker_outcome(evidence=ev)
                self.assertNotIn(X, str(traceback.format_exception(c.exception)))

    def test_36_both_orders(self):
        for a in S:
            for b in S:
                want = WANT.get((a, b), "hold")
                self.check(want, (I, a), (T, b))
                self.check(want, (T, b), (I, a))

    def test_wrong_count(self):
        self.check("hold")
        for r in (I, T):
            for a in S:
                self.check("hold", (r, a))
                for b in S:
                    self.check("hold", (r, a), (r, b))
                    self.check("hold", (I, a), (T, a), (r, b))

    def test_outer_type(self):
        ok = (I, E), (T, E)
        self.bad(None, X, [X], list(ok), dict(ok), iter(ok), Tup(ok))

    def test_bad_items(self):
        bad = [None, X, [T, E], Tup((T, E)), (), (X,), (E, T), (T, E, X)]
        vals = X, "", "Test", "Ended", None, [X], Str(T), Str(E)
        bad += [(v, E) for v in vals] + [(T, v) for v in vals]
        a, b, c = (I, E), (I, R), (T, E)
        for p in bad:
            self.bad((p,), (a, p), (p, a), (b, p), (p, b), (a, a, p), (a, c, c, p))

    def test_keyword_only(self):
        with self.assertRaises(TypeError):
            worker_outcome(())

if __name__ == "__main__":
    unittest.main()
