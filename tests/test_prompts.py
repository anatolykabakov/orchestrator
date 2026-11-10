"""Промпты: один шаблон на ход в config/prompts, мёртвых md нет, шаблоны рендерятся."""

import glob
import os
import re
import unittest

from orchestrator.agents import prompts

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _used_names() -> set[str]:
    """Имена md, на которые ссылаются код (render/text) и сами шаблоны ({p[...]})."""
    names = set()
    for f in glob.glob(os.path.join(ROOT, "agents", "*.py")):
        names |= set(re.findall(r'prompts\.(?:render|text)\(\s*"([\w.]+)"', open(f, encoding="utf-8").read()))
    names |= set(re.findall(r'(?:render|text)\(\s*"([\w.]+)"', open(prompts.__file__, encoding="utf-8").read()))
    for f in glob.glob(os.path.join(prompts._DIR, "*.md")):
        names |= set(re.findall(r"\{p\[([\w.]+)\]\}", open(f, encoding="utf-8").read()))
    return names


class TestPromptFiles(unittest.TestCase):
    def test_no_dead_or_missing_prompts(self):
        defined = {
            f"{os.path.basename(f)[:-3]}.{sec}"
            for f in glob.glob(os.path.join(prompts._DIR, "*.md"))
            for sec in prompts.sections(os.path.basename(f)[:-3])
        }
        used = _used_names()
        self.assertEqual(defined - used, set(), "мёртвые секции в config/prompts")
        self.assertEqual(used - defined, set(), "ссылки на несуществующие секции")

    def test_unknown_prompt_names_file_and_section(self):
        with self.assertRaisesRegex(KeyError, "секции 'nope'.*review.md"):
            prompts.text("review.nope")

    def test_review_keeps_source_order_and_runbook_above_it(self):
        s = prompts.render("review.mr", runbook=prompts.runbook("КАРТА"), diff="DIFF_BODY")
        self.assertLess(s.index("КАРТА"), s.index("1. рунбук"))  # «рунбук (выше)» — правда выше
        self.assertLess(s.index("1. рунбук"), s.index("2. код"))
        self.assertIn("верь коду", s)
        self.assertTrue(s.rstrip().endswith("DIFF_BODY"))

    def test_turn_templates_render(self):
        r = prompts.render
        r("fix_comments.triage", context="", runbook="", mr="m", ticket="", branch="b", repo="r",
          resume="", title="t", description="d", threads="#1")
        r("fix_comments.fix", repo="r", tasks="#1 x")
        r("fix_comments.description", mr="m", notes="-", done="-", body="b")
        r("fix_pipeline.fix_ci", tools="", context="", runbook="", mr="m", sha="s", trace="t", repo_dir="r")
        r("task.plan", tools="", runbook="", key="K", status="s", summary="S", description="d",
          comments="c", ws="w", repos="-")
        r("task.solve", tools="", key="K", context="- f: v", steps="#1 x — готово, когда: y")
        r("task.nudge", missing="#2", why="#2: нет результата")
        r("task.implement", tools="", key="K", steps="#1 [r/, ветка b] t: a | Тест: x")
        r("digest.status", tools="", context="", who="w", since="s", events="e", facts="f")
        r("chat.mm", ticket="", query="q")
        s = r("chat.mr", context="", readonly="", mr="m", url="u", ticket="", history="", query="q")
        self.assertIn("no longer available", s)  # {p[session.tools_resume]} вставился
        self.assertNotIn("{", s.split("# СООБЩЕНИЕ")[0].replace("{{", ""))

    def test_tools_note_only_when_resuming(self):
        self.assertEqual(prompts.tools_note(""), "")
        self.assertIn("no longer available", prompts.tools_note("ses_x"))


if __name__ == "__main__":
    unittest.main()
