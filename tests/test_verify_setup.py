"""verify новой репы — один шаг: ход модели по .gitlab-ci.yml → var/verify/<репа>.sh (agents/shared/verify)."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.shared import verify as V
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.services.vcs import build_gate as BG
from orchestrator.core.settings import Settings

CI = "stages: [build]\nbuild:\n  script:\n    - npm ci\n    - npm test\n"
SCRIPT = "#!/usr/bin/env bash\nset -euo pipefail\nnpm ci\nnpm test\n"


class _Eng:
    def __init__(self, answers):
        self.answers, self.prompts = list(answers), []

    def run_json(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.answers.pop(0), "sid"


class TestVerifyFromCi(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.wt = os.path.join(tmp, "repo")
        os.makedirs(self.wt)
        self.gen = os.path.join(tmp, "gen")
        p = mock.patch.object(BG, "GEN_VERIFY_DIR", self.gen)
        p.start()
        self.addCleanup(p.stop)
        q = mock.patch.object(V, "GEN_VERIFY_DIR", self.gen)
        q.start()
        self.addCleanup(q.stop)
        self.ledger = Ledger(os.path.join(tmp, "l.sqlite3"))
        self.reports = []

    def ctx(self, answers):
        self.eng = _Eng(answers)
        c = Context(
            Settings({}), SimpleNamespace(engine=self.eng), self.ledger, Logger(quiet=True), run_id="r1", dry_run=False
        )
        c.report = lambda target, text, once="": self.reports.append(text)
        return c

    def _ci(self, text=CI):
        with open(os.path.join(self.wt, ".gitlab-ci.yml"), "w") as f:
            f.write(text)

    def test_script_built_from_ci_and_used_by_gate(self):
        self._ci()
        ctx = self.ctx([{"script": SCRIPT, "covers": "build: npm ci + npm test"}])
        self.assertTrue(V.ensure_verify(ctx, "g/viz", self.wt))
        self.assertIn("npm test", self.eng.prompts[0])  # CI — в промпте
        cmd, origin = BG.verify_cmd({}, "g/viz", self.wt)
        self.assertEqual(origin, "var/verify (из .gitlab-ci.yml)")
        self.assertIn("ORC_VERIFY=", cmd)
        self.assertTrue(any("собрал verify для g/viz" in r for r in self.reports))
        self.assertTrue(V.ensure_verify(ctx, "g/viz", self.wt))  # дальше — без модели
        self.assertEqual(len(self.eng.prompts), 1)

    def test_bad_script_goes_to_me_and_same_ci_not_retried(self):
        self._ci()
        ctx = self.ctx([{"script": "#!/usr/bin/env bash\nif then\n"}])
        self.assertFalse(V.ensure_verify(ctx, "g/viz", self.wt))
        self.assertTrue(any("❗ к тебе" in r and "синтаксис bash" in r for r in self.reports))
        self.assertFalse(V.ensure_verify(ctx, "g/viz", self.wt))  # тот же CI — второго хода нет
        self.assertEqual(len(self.eng.prompts), 1)
        self._ci(CI + "# новая джоба\n")  # CI поменялся — пробуем снова
        self.eng.answers.append({"script": SCRIPT, "covers": "build"})
        self.assertTrue(V.ensure_verify(ctx, "g/viz", self.wt))

    def test_no_ci_no_turn(self):
        ctx = self.ctx([])
        self.assertFalse(V.ensure_verify(ctx, "g/viz", self.wt))
        self.assertEqual(self.eng.prompts, [])

    def test_existing_verify_no_turn(self):
        self._ci()
        ctx = self.ctx([])
        with mock.patch.object(V.repo, "build_configured", return_value=True):
            self.assertTrue(V.ensure_verify(ctx, "g/viz", self.wt))
        self.assertEqual(self.eng.prompts, [])

    def test_manual_verify_wins_over_generated(self):
        os.makedirs(self.gen)
        with open(os.path.join(self.gen, "adas__replay.sh"), "w") as f:
            f.write(SCRIPT)
        self.assertEqual(BG.verify_cmd({}, "adas/replay", self.wt)[1], "config/verify")


if __name__ == "__main__":
    unittest.main()
