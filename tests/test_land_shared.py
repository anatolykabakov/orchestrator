"""Общая часть посадки правки (work.repair_once / drop_red) — её зовут work.land и task/land.land_repo (27.11, ревью)."""

import unittest
from types import SimpleNamespace

from orchestrator.agents.shared import land as W
from orchestrator.core.context import Logger


class TestRepairOnce(unittest.TestCase):
    def setUp(self):
        self.ctx = SimpleNamespace(log=Logger(quiet=True))

    def test_red_gets_one_turn_and_recheck(self):
        turns = []
        why = W.repair_once(self.ctx, "сборка красная — упали тесты: a", turns.append, lambda: "", "x")
        self.assertEqual((why, len(turns)), ("", 1))
        still = W.repair_once(self.ctx, "сборка красная — x", lambda w: None, lambda: "сборка красная — x", "x")
        self.assertEqual(still, "сборка красная — x (после хода починки)")

    def test_no_turn_for_other_reasons_or_untouched_tree(self):
        self.assertEqual(
            W.repair_once(self.ctx, "кодер правил lock", lambda w: 1 / 0, lambda: "", "x"), "кодер правил lock"
        )
        self.assertEqual(W.repair_once(self.ctx, "сборка красная", lambda w: False, lambda: "", "x"), "сборка красная")
        self.assertEqual(
            W.repair_once(self.ctx, "сборка красная", lambda w: True, lambda: "", "x", dirty=lambda: False),
            "сборка красная",
        )


class TestDropRed(unittest.TestCase):
    def test_patch_saved_then_undone(self):
        log = []
        dest = W.drop_red(
            "/wt",
            "/t/p.patch",
            dirty=lambda: True,
            undo=lambda: log.append("undo"),
            save=lambda path, d: log.append(("save", d)),
        )
        self.assertEqual(dest, "/t/p.patch")
        self.assertEqual(log, [("save", "/t/p.patch"), "undo"])

    def test_clean_tree_no_patch_still_undone(self):
        log = []
        self.assertEqual(
            W.drop_red("/wt", "/t/p.patch", lambda: False, lambda: log.append("undo"), save=lambda *a: 1 / 0), ""
        )
        self.assertEqual(log, ["undo"])


if __name__ == "__main__":
    unittest.main()
