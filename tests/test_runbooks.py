import os
import tempfile
import unittest

from orchestrator_mvp.services import Control, ScriptedBackend
from orchestrator_mvp.services.agentloop import run_analysis
from orchestrator_mvp.services.runbooks import Runbooks
from orchestrator_mvp.services.tools import FakeWorkspace, build_analysis_tools


class TestRunbooks(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="rb_")
        with open(os.path.join(self.dir, "p.md"), "w", encoding="utf-8") as f:
            f.write("# runbook P\nсимптом X → файл y.cpp\n")
        self.rb = Runbooks({"proj": "p.md", "/abs/skip": "p.md"}, base_dir=self.dir)

    def test_get_known_project(self):
        self.assertIn("runbook P", self.rb.get("proj"))

    def test_unknown_project_is_empty(self):
        self.assertEqual(self.rb.get("nope"), "")

    def test_reread_picks_up_changes(self):
        self.assertIn("симптом X", self.rb.get("proj"))
        with open(os.path.join(self.dir, "p.md"), "w", encoding="utf-8") as f:
            f.write("# runbook P v2\n")
        self.assertIn("v2", self.rb.get("proj"))   # перечитан, не закэширован


class TestRunAnalysisRunbook(unittest.TestCase):
    def test_runbook_is_first_source(self):
        backend = ScriptedBackend(responder=lambda p: "=== finding ===\nfile: a\nline: 1\n"
                                                       "severity: low\nnote: ok\n")
        control = Control(backend)
        tools = build_analysis_tools(FakeWorkspace({"proj": {}}), "proj")
        run_analysis(control, "sys", "ЗАДАЧА-ТЕЛО", tools, runbook="RB-ОРИЕНТИР")
        seen = backend.calls[0]
        self.assertIn("РУНБУК", seen)                       # заголовок вставлен
        self.assertIn("при расхождении с кодом верь коду", seen)  # дисциплина
        self.assertLess(seen.index("RB-ОРИЕНТИР"), seen.index("ЗАДАЧА-ТЕЛО"))  # рунбук ПЕРЕД задачей

    def test_no_runbook_unchanged(self):
        backend = ScriptedBackend(responder=lambda p: "verdict: ok\nreason: -\n")
        run_analysis(Control(backend), "sys", "ЗАДАЧА", {}, runbook="")
        self.assertNotIn("РУНБУК", backend.calls[0])


if __name__ == "__main__":
    unittest.main()
