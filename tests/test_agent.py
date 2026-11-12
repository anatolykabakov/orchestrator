import unittest

from orchestrator.core import (
    Branch,
    Filter,
    ForEach,
    Limit,
    Parallel,
    Pipeline,
    Produce,
    Retry,
    Tap,
    Transient,
    SkipItem,
    agent_fn,
)
from orchestrator.core.context import Context, Logger


def _ctx():
    return Context(settings=None, services=None, ledger=None, log=Logger(quiet=True))


class TestCombinators(unittest.TestCase):
    def test_pipeline_left_to_right(self):
        p = Pipeline("p", [lambda c, v: v + 1, lambda c, v: v * 10])
        self.assertEqual(p(_ctx(), 1), 20)

    def test_pipe_operator(self):
        inc = agent_fn("inc")(lambda c, v: v + 1)
        dbl = agent_fn("dbl")(lambda c, v: v * 2)
        self.assertEqual((inc | dbl)(_ctx(), 3), 8)

    def test_foreach_collect_skips_failures(self):
        def flaky(c, x):
            if x == 2:
                raise ValueError("boom")
            if x == 3:
                raise SkipItem("skip")
            return x * 10

        out = ForEach(flaky, on_error="collect")(_ctx(), [1, 2, 3, 4])
        self.assertEqual(out, [10, 40])

    def test_foreach_raise_propagates(self):
        def boom(c, x):
            raise ValueError("x")

        with self.assertRaises(ValueError):
            ForEach(boom, on_error="raise")(_ctx(), [1])

    def test_foreach_parallel_preserves_order(self):
        out = ForEach(lambda c, x: x * x, parallel=4)(_ctx(), [1, 2, 3, 4, 5])
        self.assertEqual(out, [1, 4, 9, 16, 25])

    def test_branch(self):
        b = Branch(lambda v: v > 0, then=lambda c, v: "pos", otherwise=lambda c, v: "neg")
        self.assertEqual(b(_ctx(), 5), "pos")
        self.assertEqual(b(_ctx(), -5), "neg")

    def test_filter_and_limit(self):
        self.assertEqual(Filter(lambda x: x % 2 == 0)(_ctx(), [1, 2, 3, 4]), [2, 4])
        self.assertEqual(Limit(2)(_ctx(), [1, 2, 3, 4]), [1, 2])
        self.assertEqual(Limit(lambda c: 3)(_ctx(), [1, 2, 3, 4, 5]), [1, 2, 3])

    def test_produce_ignores_input(self):
        self.assertEqual(Produce(lambda c: 42)(_ctx(), "ignored"), 42)

    def test_tap_passthrough(self):
        seen = []
        out = Tap(lambda c, v: seen.append(v))(_ctx(), 7)
        self.assertEqual(out, 7)
        self.assertEqual(seen, [7])

    def test_parallel_fan_in(self):
        out = Parallel({"a": lambda c, v: v + 1, "b": lambda c, v: v - 1})(_ctx(), 10)
        self.assertEqual(out, {"a": 11, "b": 9})

    def test_retry_only_transient(self):
        calls = {"n": 0}

        def sometimes(c, v):
            calls["n"] += 1
            if calls["n"] < 3:
                raise Transient("flake")
            return "ok"

        r = Retry(sometimes, attempts=5, sleep=lambda s: None)
        self.assertEqual(r(_ctx(), None), "ok")
        self.assertEqual(calls["n"], 3)

    def test_retry_does_not_catch_permanent(self):
        def boom(c, v):
            raise ValueError("permanent")

        with self.assertRaises(ValueError):
            Retry(boom, attempts=3, sleep=lambda s: None)(_ctx(), None)


if __name__ == "__main__":
    unittest.main()
