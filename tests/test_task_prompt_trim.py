"""Промпт плана задачи без лишнего (21.11 ADAS-55323): паспорт ноды — один раз, «ОТКРЫТЫЕ MR» — по репам задачи."""

import unittest
from types import SimpleNamespace

from orchestrator.agents import task as T

PASSPORT = "# Паспорт ноды gnss_node — adcu @ 07bc\n" + "строка паспорта " * 40 + "\n## Вызовы\n- :2150 Handle\n"


class TestPromptTrim(unittest.TestCase):
    def test_passport_from_description_is_not_repeated_in_comment(self):
        tk = {"description": "DoD\n\n" + PASSPORT, "comments": [{"author": "я", "body": "Сделай тест.\n\n" + PASSPORT}]}
        out = T._comments(tk)
        self.assertIn("Сделай тест.", out)
        self.assertIn("см. описание задачи выше", out)
        self.assertNotIn("строка паспорта", out)

    def test_open_mrs_only_of_named_repos(self):
        mrs = [
            {"id": "adas/mw/adcu/adcu_soc_sw!2935", "title": "x", "branch": "b", "mine": True},
            {"id": "adas/software/appware!376", "title": "y", "branch": "c", "mine": True},
        ]
        ctx = SimpleNamespace(
            services=SimpleNamespace(gitlab=SimpleNamespace(open_mrs=lambda: mrs)),
            log=SimpleNamespace(info=lambda *a: None),
        )
        out = T.open_mrs_block(ctx, "ADAS-55323", "миграция gnss_node в adcu_soc_sw")
        self.assertIn("adcu_soc_sw!2935", out)
        self.assertNotIn("appware!376", out)
        self.assertIn("appware!376", T.open_mrs_block(ctx, "ADAS-55323", "ни одной репы"))


class TestNudge(unittest.TestCase):
    def test_refusal_is_not_nudged(self):
        from orchestrator.agents import taskctx

        self.assertTrue(taskctx._refusal('{"skipped": [{"n": 1, "reason": "lock-файл — только CI"}]}'))
        self.assertTrue(taskctx._refusal("Перегенерировать lock нельзя: нет доступа к conan-remote"))
        self.assertFalse(taskctx._refusal("cause: не объявлена x\nfix: объявил"))


if __name__ == "__main__":
    unittest.main()
