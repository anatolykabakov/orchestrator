"""Формат коммита и ветки задачи по правилам репы (appware: `[ADAS-N]: …`, ветка `ADAS-N/topic`)."""

import unittest
from types import SimpleNamespace

from orchestrator.agents.task import land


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

    def test_cyrillic_topic_falls_back(self):
        self.assertEqual(land._slug("Поправить пул"), "")


if __name__ == "__main__":
    unittest.main()
