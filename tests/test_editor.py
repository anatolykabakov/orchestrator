"""Редактор перед публикацией: переписывает для человека, но не теряет факты; сбой — исходный текст."""

import unittest

from orchestrator.agents.shared import editor
from orchestrator.core.settings import Settings
from orchestrator.core.services import disclosure
from orchestrator.core.services.engines.base import EngineBase

SRC = (
    "Ход починки: сборка красная — упали тесты: gnss_full_cycle_aw (лог: /workspace/atom/orchestrator/var/traces/"
    "build-adcu_soc_sw-20261121-164130.log). Поправил `tests/adapter/gnss_full_cycle_test.cpp:333` в "
    "adas/mw/adcu/adcu_soc_sw!2948 (ADAS-55323), коммит 7d3d7427, см. https://gitlab.int.e-kama.com/x/-/merge_requests/2948"
)


class Eng(EngineBase):
    def __init__(self, out):
        self.out, self.calls = out, 0

    def ask(self, prompt, timeout=None):
        self.calls += 1
        if isinstance(self.out, Exception):
            raise self.out
        return self.out


GOOD = (
    "Упал тест gnss_full_cycle_aw — поправил `tests/adapter/gnss_full_cycle_test.cpp:333` в "
    "adas/mw/adcu/adcu_soc_sw!2948 (ADAS-55323), коммит 7d3d7427: https://gitlab.int.e-kama.com/x/-/merge_requests/2948."
)


class TestEditor(unittest.TestCase):
    def _p(self, out, **cfg):
        return editor.make(Settings({"editor": {"min_chars": 10, **cfg}}), Eng(out))

    def test_keeps_facts_drops_local_paths(self):
        self.assertEqual(self._p(GOOD)(SRC, "gitlab"), GOOD)

    def test_lost_fact_keeps_source(self):
        bad = GOOD.replace(":333", "")
        self.assertEqual(self._p(bad)(SRC, "gitlab"), SRC)

    def test_failure_or_bloat_keeps_source(self):
        self.assertEqual(self._p(RuntimeError("x"))(SRC, "gitlab"), SRC)
        self.assertEqual(self._p(GOOD * 5)(SRC, "gitlab"), SRC)
        self.assertEqual(self._p("")(SRC, "gitlab"), SRC)

    def test_only_configured_targets_and_sizes(self):
        eng = Eng(GOOD)
        p = editor.make(Settings({"editor": {"min_chars": 10}}), eng)
        self.assertEqual(p(SRC, "mm"), SRC)
        self.assertEqual(p("коротко", "gitlab"), "коротко")
        self.assertEqual(eng.calls, 0)
        self.assertIsNone(editor.make(Settings({"editor": {"enabled": False}}), eng))

    def test_mark_applies_polish_once(self):
        try:
            disclosure.POLISH = lambda t, w: "ОТРЕДАКТИРОВАНО " + t
            once = disclosure.mark(SRC, "fix_comments")
            self.assertIn("ОТРЕДАКТИРОВАНО", once)
            self.assertEqual(disclosure.mark(once, "fix_comments"), once)  # уже помечен — второй раз не трогаем
        finally:
            disclosure.POLISH = None


if __name__ == "__main__":
    unittest.main()
