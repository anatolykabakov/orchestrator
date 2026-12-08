"""Формат коммита и ветки задачи по правилам репы (appware: `[ADAS-N]: …`, ветка `ADAS-N/topic`)."""

import unittest
from types import SimpleNamespace

from orchestrator.agents.task import checkout as land


class _S(dict):
    def get(self, k, d=None):
        return super().get(k, d)


class TestRepoStyle(unittest.TestCase):
    def ctx(self):
        return SimpleNamespace(
            settings=_S(repo_style={"g/appware": {"commit": "[{key}]: {title}", "branch": "{key}/{topic}"}})
        )

    def test_repo_rule_and_default(self):
        st = land.repo_style(self.ctx(), "g/appware")
        self.assertEqual(st["commit"].format(key="ADAS-1", title="Fix pools"), "[ADAS-1]: Fix pools")
        self.assertEqual(
            st["branch"].format(key="ADAS-1", topic=land._slug("Thread pool: names!")), "ADAS-1/thread-pool-names"
        )
        other = land.repo_style(self.ctx(), "g/lmb")
        self.assertEqual((other["commit"], other["branch"]), ("{key}: {title}", "orc/{key}"))

    def test_shipped_config_parses_to_dicts(self):
        # 04.12 ADAS-55783: `appware: {commit: …}` — свой парсер YAML flow-мап не знает, пришла строка, и каждая
        # задача по appware падала «'str' object has no attribute 'get'» до первого шага
        import os

        from orchestrator.core.settings import parse_yaml

        path = os.path.join(os.path.dirname(land.__file__), "..", "..", "config", "settings.yaml")
        rs = parse_yaml(open(path, encoding="utf-8").read())["repo_style"]
        for repo in rs:
            st = land.repo_style(SimpleNamespace(settings=_S(repo_style=rs)), repo)
            self.assertTrue(st["commit"].format(key="ADAS-1", title="t"), repo)
        self.assertEqual(rs["adas/software/appware"]["branch"], "{key}/{topic}")

    def test_cyrillic_topic_falls_back(self):
        self.assertEqual(land._slug("Поправить пул"), "")


if __name__ == "__main__":
    unittest.main()
