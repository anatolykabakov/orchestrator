"""ci_job_play: ручная джоба — только в моём MR и только со статусом manual."""

import unittest
from unittest import mock

from orchestrator.agents.mcp import gitlab as M
from orchestrator.agents.mcp.gitlab_tools import common as GC  # клиенты MCP живут здесь


class GL:
    def __init__(self, mine=True):
        self.mine, self.played = mine, []

    def get_mr(self, mr):
        return {"id": mr, "mine": self.mine, "author": "x"}

    def jobs(self, mr):
        return [
            {"id": 1, "name": "conan-lock-update", "status": "manual", "stage": "lock"},
            {"id": 2, "name": "build", "status": "failed", "stage": "build"},
        ]

    def play_job(self, mr, jid):
        self.played.append(jid)


class TestCiJobPlay(unittest.TestCase):
    def test_plays_manual_job_in_my_mr(self):
        gl = GL()
        with mock.patch.object(GC, "_gl", return_value=gl):
            out = M._ci_job_play({"mr": "a/b!1", "job": "conan-lock-update"})
        self.assertEqual(gl.played, [1])
        self.assertIn("запущена ручная джоба conan-lock-update", out)

    def test_refuses_foreign_mr_and_non_manual(self):
        gl = GL(mine=False)
        with mock.patch.object(GC, "_gl", return_value=gl):
            self.assertIn("не мой MR", M._ci_job_play({"mr": "a/b!1", "job": "conan-lock-update"}))
        gl = GL()
        with mock.patch.object(GC, "_gl", return_value=gl):
            self.assertIn("не найдена", M._ci_job_play({"mr": "a/b!1", "job": "build"}))
        self.assertEqual(gl.played, [])


if __name__ == "__main__":
    unittest.main()
