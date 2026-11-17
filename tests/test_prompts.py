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
    for f in glob.glob(os.path.join(ROOT, "agents", "**", "*.py"), recursive=True):
        src = open(f, encoding="utf-8").read()
        names |= set(re.findall(r'prompts\.(?:render|text)\(\s*"([\w.]+)"', src))
        names |= set(re.findall(r'prompts\.rules\(\s*\w+,\s*\w+,\s*"([\w.]+)"', src))
    names |= set(re.findall(r'(?:render|text)\(\s*"([\w.]+)"', open(prompts.__file__, encoding="utf-8").read()))
    for f in glob.glob(os.path.join(prompts._DIR, "*.md")):
        names |= set(re.findall(r"\{p\[([\w.]+)\]\}", open(f, encoding="utf-8").read()))
    # строки действий реестра возможностей: actions.<имя> и actions.step_<имя> (agents/capabilities)
    from orchestrator.agents import capabilities as caps

    caps.load()
    # рецепты гейта формулы AW: секции aw.<recipe> (services/aw_migration.formula_gate)
    src = open(os.path.join(ROOT, "services", "aw_migration.py"), encoding="utf-8").read()
    names |= {
        f"aw.{r}"
        for r in re.findall(r'"recipe":\s*"(\w+)"', src) + re.findall(r'"(contract_oracle|contract)" if moved', src)
    }
    names |= {f"actions.{n}" for n in caps._CAPS} | {
        f"actions.step_{n}" for n, c in caps._CAPS.items() if "step" in c.runners
    }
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
        # возможность без строки в actions.md — не показывается модели отдельно (unwait — в строке wait, answer — не блок)
        missing = {u for u in used - defined if not u.startswith("actions.")}
        self.assertEqual(missing, set(), "ссылки на несуществующие секции")

    def test_unknown_prompt_names_file_and_section(self):
        with self.assertRaisesRegex(KeyError, "секции 'nope'.*review.md"):
            prompts.text("review.nope")

    def test_review_prompt_runbook_first_and_slash_for_claude(self):
        s = prompts.render(
            "review.review",
            slash="/code-review high\n\n",
            runbook=prompts.runbook("КАРТА"),
            mr="g/p!5",
            title="t",
            target="master",
            base="abc",
            context="CTX",
        )
        self.assertTrue(s.startswith("/code-review high"))
        self.assertLess(s.index("КАРТА"), s.index("ИСЧЕРПЫВАЮЩЕЕ"))
        self.assertIn("CTX", s)
        f = prompts.render(
            "review.filter",
            mode="",
            max_nits=3,
            style=prompts.text("review.style"),
            anchors="src/x.cpp: 11-12",
            context="",
            existing="-",
            report="R",
            max_comments=6,
        )
        self.assertIn("src/x.cpp: 11-12", f)

    def test_turn_templates_render(self):
        r = prompts.render
        r(
            "gitlab_comments.triage",
            context="",
            runbook="",
            rules="",
            decisions="",
            mr="m",
            ticket="",
            branch="b",
            repo="r",
            resume="",
            title="t",
            description="d",
            threads="#1",
        )
        r("gitlab_comments.fix", repo="r", tasks="#1 x", rules="")
        r("gitlab_comments.description", mr="m", notes="-", done="-", body="b")
        r("fix_pipeline.fix_ci", tools="", context="", runbook="", rules="", mr="m", sha="s", trace="t", repo_dir="r")
        r(
            "task.plan",
            tools="",
            runbook="",
            key="K",
            status="s",
            summary="S",
            description="d",
            comments="c",
            ws="w",
            repos="-",
        )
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


class TestOncePerSession(unittest.TestCase):
    """Правила хода и рунбуки — в сессию один раз; дальше ссылка; раз в REFRESH_TURNS — снова целиком."""

    def _ctx(self):
        import tempfile
        from types import SimpleNamespace
        from orchestrator.core.ledger import Ledger

        return SimpleNamespace(ledger=Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3")))

    def test_rules_once_then_ref_then_refresh(self):
        ctx = self._ctx()
        full, sent = prompts.rules(ctx, "", "gitlab_comments.triage_rules", "Т")  # новая сессия
        self.assertIn("По каждому треду реши", full)
        prompts.mark_sent(ctx, "ses1", sent)
        ref, sent = prompts.rules(ctx, "ses1", "gitlab_comments.triage_rules", "Т")
        self.assertNotIn("По каждому треду реши", ref)
        self.assertIn("те же, что выше", ref)
        for _ in range(prompts.REFRESH_TURNS):
            prompts.mark_sent(ctx, "ses1", [])
        again, _ = prompts.rules(ctx, "ses1", "gitlab_comments.triage_rules", "Т")
        self.assertIn("По каждому треду реши", again)

    def test_skill_runbook_is_one_line(self):
        ctx = self._ctx()
        body, sent = prompts.runbooks_once(ctx, "", [("g/ldw", "КАРТА LDW", "/x/SKILL.md", "runbook-ldw")])
        self.assertNotIn("КАРТА LDW", body)
        self.assertIn("скилл `runbook-ldw`", body)
        self.assertEqual(sent, [])

    def test_runbooks_full_once_then_paths(self):
        ctx = self._ctx()
        items = [("g/ldw", "КАРТА LDW", "config/runbooks/ldw.md")]
        body, sent = prompts.runbooks_once(ctx, "s", items)
        self.assertIn("КАРТА LDW", body)
        prompts.mark_sent(ctx, "s", sent)
        body, sent = prompts.runbooks_once(ctx, "s", items)
        self.assertNotIn("КАРТА LDW", body)
        self.assertIn("config/runbooks/ldw.md", body)
        self.assertEqual(sent, [])


class TestDecisions(unittest.TestCase):
    """Журнал решений MR: решённые треды — в сессию по разу; по модулям текущих тредов — подробно."""

    def _ctx(self):
        import os, tempfile
        from types import SimpleNamespace
        from orchestrator.core.ledger import Ledger

        return SimpleNamespace(ledger=Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3")))

    LOG = [
        {
            "id": "z1",
            "path": "src/aw_parameters.cpp",
            "line": 356,
            "who": "zein",
            "ask": "runtime tuning should NOT be persistent",
            "by": "me",
            "outcome": "closed by appware pin" + " x" * 300,
        },
        {
            "id": "i2",
            "path": "conan/conanfile.py",
            "line": 129,
            "who": "zein",
            "ask": "stable before merge",
            "by": "me",
            "outcome": "pinned 2.7.0-rc.1",
        },
    ]

    def test_once_per_session_and_near_files_in_detail(self):
        from orchestrator.agents import prompts as P

        ctx = self._ctx()
        block, kinds = P.decisions_once(ctx, "ses1", self.LOG, ["src/aw_parameters.hpp"])
        self.assertIn("runtime tuning should NOT be persistent", block)
        self.assertIn("conanfile.py:129", block)
        self.assertGreater(len(block.split("closed by appware pin")[1]), 300)  # тот же модуль — подробно
        P.mark_sent(ctx, "ses1", kinds)
        block2, kinds2 = P.decisions_once(ctx, "ses1", self.LOG, ["src/other.cpp"])
        self.assertEqual((block2, kinds2), ("", []))  # уже в сессии
        block3, _ = P.decisions_once(ctx, "ses1", self.LOG, ["src/aw_parameters.cpp"])
        self.assertIn("persistent", block3)  # тот же модуль — напомнить снова
        self.assertNotIn("conanfile", block3)


if __name__ == "__main__":
    unittest.main()


class TestLenientRender(unittest.TestCase):
    def test_missing_field_is_empty_not_keyerror(self):
        s = prompts.render(
            "gitlab_comments.triage",
            context="",
            runbook="",
            rules="",
            mr="m",
            ticket="",
            branch="b",
            repo="r",
            resume="",
            title="t",
            description="d",
            threads="#1",
        )
        self.assertIn("#1", s)  # {decisions} не передан — пусто, а не KeyError
