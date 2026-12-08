import unittest

from orchestrator.core import (
    Filter,
    ForEach,
    Limit,
    Pipeline,
    Produce,
    SkipItem,
)
from orchestrator.core.agent import FunctionAgent
from orchestrator.core.context import Context, Logger


def _ctx():
    return Context(settings=None, services=None, ledger=None, log=Logger(quiet=True))


class TestCombinators(unittest.TestCase):
    def test_pipeline_left_to_right(self):
        p = Pipeline("p", [lambda c, v: v + 1, lambda c, v: v * 10])
        self.assertEqual(p(_ctx(), 1), 20)

    def test_pipe_operator(self):
        inc = FunctionAgent(lambda c, v: v + 1, name="inc")
        dbl = FunctionAgent(lambda c, v: v * 2, name="dbl")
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

    def test_filter_and_limit(self):
        self.assertEqual(Filter(lambda x: x % 2 == 0)(_ctx(), [1, 2, 3, 4]), [2, 4])
        self.assertEqual(Limit(2)(_ctx(), [1, 2, 3, 4]), [1, 2])
        from orchestrator.core import Settings

        ctx = Context(settings=Settings({"x": {"max": 1}}), services=None, ledger=None, log=Logger(quiet=True))
        self.assertEqual(Limit("x.max", 3)(ctx, [1, 2, 3]), [1])  # ключ настройки
        self.assertEqual(Limit("x.none", 3)(ctx, [1, 2, 3, 4]), [1, 2, 3])  # нет ключа — умолчание
        cut = []  # 27.11 (ревью): остаток — в rest (разбудить на следующий прогон), а не молча
        self.assertEqual(Limit(2, rest=lambda c, xs: cut.extend(xs))(_ctx(), [1, 2, 3, 4]), [1, 2])
        self.assertEqual(cut, [3, 4])

    def test_produce_ignores_input(self):
        self.assertEqual(Produce(lambda c: 42)(_ctx(), "ignored"), 42)


if __name__ == "__main__":
    unittest.main()
