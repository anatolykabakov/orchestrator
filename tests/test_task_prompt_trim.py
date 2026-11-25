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


class TestPromptTrim2(unittest.TestCase):
    """25.11 (ревью сессий ADAS-55322): MR и паспорта бэгов — 53% промпта плана."""

    def _ctx(self, mrs, files=("a.cpp", "b.cpp")):
        return SimpleNamespace(
            services=SimpleNamespace(gitlab=SimpleNamespace(open_mrs=lambda: mrs, changed_files=lambda mid: list(files))),
            log=SimpleNamespace(info=lambda *a: None),
        )

    def test_repo_name_matches_dash_or_underscore(self):
        mrs = [
            {"id": "adas/motion-planning!307", "title": "x", "branch": "b", "mine": True},
            {"id": "adas/software/appware!376", "title": "y", "branch": "c", "mine": True},
        ]
        out = T.open_mrs_block(self._ctx(mrs), "ADAS-55322", "фикс в motion_planning 2.14.1")
        self.assertIn("motion-planning!307", out)
        self.assertNotIn("appware!376", out)

    def test_no_repo_named_brief_without_files(self):
        mrs = [{"id": f"g/r{i}!{i}", "title": "t", "branch": "b", "mine": True} for i in range(15)]
        out = T.open_mrs_block(self._ctx(mrs), "ADAS-1", "ни одной репы")
        self.assertNotIn("a.cpp", out)
        self.assertIn("ещё 3", out)

    def test_passports_compact_and_grouped(self):
        p = lambda bag: (  # noqa: E731
            f"{bag}: запись 09:42–09:43 UTC\nсеанс ПО: bev 08:27\n  versions_adas 09:34: 7df6 «x»\n"
            "СБОРКА: adcu_soc_sw 7df6 (git_info)\nтопики: a есть\nноды включены (node_run_config): " + "n, " * 30
            + "\nрежим DA (node_run_config): da=true\nпакеты (conan.lock коммита): navigation 0.16.0, appware 2.7.0\n"
        )
        out = T.compact_passports([p("BAG_A"), p("BAG_B")])
        self.assertIn("BAG_A, BAG_B:", out)
        self.assertEqual(out.count("СБОРКА"), 1)
        self.assertNotIn("versions_adas 09:34", out)
        self.assertNotIn("ноды включены", out)
        self.assertIn("appware 2.7.0", out)
