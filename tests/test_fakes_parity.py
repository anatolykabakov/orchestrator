"""Заглушки повторяют интерфейс боевых сервисов (02.12): иначе код страхуется hasattr/is None от неполных заглушек —
было ~160 таких проверок. Метод появился в *Live — тест падает, пока его нет в заглушке (с той же сигнатурой имён)."""

import inspect
import unittest

from orchestrator.core.services.fakes import FakeGitlab, FakeJira, FakeMattermost
from orchestrator.core.services.gitlab_api.live import GitlabLive
from orchestrator.core.services.integrations.jira import JiraLive
from orchestrator.core.services.integrations.mattermost import MattermostLive


def _public(cls) -> dict:
    return {n: v for n, v in inspect.getmembers(cls) if not n.startswith("_") and callable(v)}


def _params(fn) -> list[str]:
    return [p for p in inspect.signature(fn).parameters if p != "self"]


class FakesParityTest(unittest.TestCase):
    PAIRS = ((GitlabLive, FakeGitlab), (JiraLive, FakeJira), (MattermostLive, FakeMattermost))

    def test_every_live_method_in_fake(self):
        for live, fake in self.PAIRS:
            missing = sorted(set(_public(live)) - set(_public(fake)))
            self.assertEqual(missing, [], f"{fake.__name__} без методов {live.__name__}")

    def test_same_parameter_names(self):
        for live, fake in self.PAIRS:
            lp, fp = _public(live), _public(fake)
            for name in sorted(set(lp) & set(fp)):
                self.assertEqual(
                    _params(lp[name]), _params(fp[name]), f"{fake.__name__}.{name}: параметры не как у {live.__name__}"
                )

    def test_live_flag(self):
        self.assertTrue(GitlabLive.live)
        self.assertFalse(FakeGitlab().live)


if __name__ == "__main__":
    unittest.main()
