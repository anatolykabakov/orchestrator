import json
import os
import tempfile
import time
import unittest
from unittest import mock

from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services import health


class HealthTest(unittest.TestCase):
    def test_model_url_from_opencode_config(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"model": "local/q", "provider": {"local": {"options": {"baseURL": "http://h:1/v1/"}}}}, f)
        self.assertEqual(health._model_url(f.name), "http://h:1/v1")

    def test_one_failure_does_not_stop_others_and_stale_daemon_is_red(self):
        state = tempfile.mkdtemp()
        led = Ledger(os.path.join(state, "ledger.sqlite3"), clock=lambda: time.time() - 7200)
        led.start_run("r1", "gitlab-comments", "gitlab_comments", "interval", False)  # 2 ч назад
        with (
            mock.patch.object(health, "_model_url", side_effect=OSError("нет конфига")),
            mock.patch("orchestrator.core.services.GitlabLive", side_effect=RuntimeError("нет токена")),
            mock.patch("orchestrator.core.services.integrations.jira.JiraLive", side_effect=RuntimeError("нет сети")),
            mock.patch(
                "orchestrator.core.services.integrations.mattermost.MattermostLive",
                side_effect=RuntimeError("нет сети"),
            ),
        ):
            res = {n: ok for n, ok, _ in health.run_checks(Settings({}), state, stale_after=60)}
        self.assertFalse(res["gitlab"])
        self.assertFalse(res["model"])
        self.assertFalse(res["daemon"])
        self.assertIn("config", res)

    def test_change_me_and_missing_ledger(self):
        st = Settings({"user": {"login": "CHANGE_ME"}})
        with (
            mock.patch("orchestrator.core.services.GitlabLive", side_effect=RuntimeError("офлайн")),
            mock.patch("orchestrator.core.services.integrations.jira.JiraLive", side_effect=RuntimeError("офлайн")),
            mock.patch(
                "orchestrator.core.services.integrations.mattermost.MattermostLive", side_effect=RuntimeError("офлайн")
            ),
            mock.patch.object(health, "_model_url", side_effect=OSError("офлайн")),
        ):
            res = {n: (ok, d) for n, ok, d in health.run_checks(st, tempfile.mkdtemp())}
        self.assertFalse(res["config"][0])
        self.assertIn("user.login", res["config"][1])
        self.assertIn("не запускался", res["daemon"][1])


class CloseInterruptedTest(unittest.TestCase):
    def test_running_from_previous_process_marked_interrupted(self):
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        led.start_run("a", "gitlab-comments", "gitlab_comments", "interval", False)
        led.start_run("b", "chat", "chat", "interval", False)
        led.finish_run("b", "ok")
        self.assertEqual(led.close_interrupted(), 1)
        self.assertEqual({r["run_id"]: r["status"] for r in led.recent_runs()}, {"a": "interrupted", "b": "ok"})
        self.assertEqual(led.close_interrupted(), 0)


if __name__ == "__main__":
    unittest.main()
