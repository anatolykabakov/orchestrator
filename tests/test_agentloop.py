import unittest

from orchestrator_mvp.services import Control, ScriptedBackend
from orchestrator_mvp.services.agentloop import parse_tool_call, run_analysis
from orchestrator_mvp.services.tools import FakeWorkspace, build_analysis_tools

TREES = {"proj": {"a.cpp": "void foo(int x){}\nvoid baz(){ foo(1); }\n"}}


def _control(responder):
    return Control(ScriptedBackend(responder=responder), model="t")


class TestParse(unittest.TestCase):
    def test_parse_tool_call(self):
        name, args = parse_tool_call("=== tool ===\nname: grep\npattern: foo\n")
        self.assertEqual(name, "grep")
        self.assertEqual(args, {"pattern": "foo"})

    def test_no_tool_is_final(self):
        self.assertIsNone(parse_tool_call("=== finding ===\nfile: x\n"))


class TestLoop(unittest.TestCase):
    def setUp(self):
        self.tools = build_analysis_tools(FakeWorkspace(TREES), "proj")

    def test_drives_tool_then_finalizes(self):
        def responder(prompt):
            if "=== tool_result ===" not in prompt:
                return "=== tool ===\nname: callers\nsymbol: foo\n"
            return "=== finding ===\nfile: a.cpp\nline: 2\nseverity: low\nnote: ok\n"
        traj = run_analysis(_control(responder), "sys", "user", self.tools, max_steps=4)
        self.assertEqual(len(traj.steps), 1)
        self.assertEqual(traj.steps[0].name, "callers")
        self.assertIn("a.cpp:2", traj.steps[0].result)   # реально дёрнул инструмент
        self.assertIn("=== finding ===", traj.final)
        self.assertEqual(traj.stopped, "final")

    def test_unknown_tool_is_text_not_crash(self):
        seq = iter([
            "=== tool ===\nname: nope\nx: 1\n",
            "=== finding ===\nfile: a\nline: 1\nseverity: low\nnote: done\n",
        ])
        traj = run_analysis(_control(lambda p: next(seq)), "s", "u", self.tools)
        self.assertTrue(traj.steps[0].result.startswith("ERROR: неизвестный"))
        self.assertIn("=== finding ===", traj.final)

    def test_missing_arg_is_text(self):
        seq = iter([
            "=== tool ===\nname: read_file\n",          # нет path
            "=== finding ===\nfile: a\nline: 1\nseverity: low\nnote: d\n",
        ])
        traj = run_analysis(_control(lambda p: next(seq)), "s", "u", self.tools)
        self.assertIn("нет обязательных аргументов", traj.steps[0].result)

    def test_step_limit(self):
        # модель всегда просит инструмент → упираемся в лимит, финал пустой
        traj = run_analysis(
            _control(lambda p: "=== tool ===\nname: callers\nsymbol: foo\n"),
            "s", "u", self.tools, max_steps=3)
        self.assertEqual(traj.stopped, "step_limit")
        self.assertEqual(len(traj.steps), 3)
        self.assertEqual(traj.final, "")


if __name__ == "__main__":
    unittest.main()
