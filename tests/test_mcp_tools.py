"""MCP: проверка аргументов, узкие ответы, шпаргалка сигнатур (26.11 — проверка ревью сессий 25.11)."""

import io
import json
import os
import sys
import unittest
from unittest import mock

from orchestrator.core.mcp import cheatsheet as mcp_cheatsheet
from orchestrator.core.mcp import gitlab as M
from orchestrator.core.mcp.gitlab_tools import common as GC  # клиенты MCP живут здесь
from orchestrator.core.mcp import server as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _call(tools, name, args):
    req = json.dumps({"id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    out = []
    with mock.patch.object(sys, "stdin", io.StringIO(req + "\n")), mock.patch.object(S, "_send", out.append):
        M.serve(tools, "t")
    return out[0]["result"]["content"][0]["text"]


class McpArgs(unittest.TestCase):
    def test_unknown_or_missing_param_names_the_fields(self):
        calls = []
        tools = {"jira_issue": ({"key": M._STR, "full": M._STR}, ["key"], "", lambda a: calls.append(a) or "ок")}
        text = _call(tools, "jira_issue", {"ticket": "ADAS-1"})
        self.assertIn("нет такого параметра: ticket", text)
        self.assertIn("не задан обязательный: key", text)
        self.assertIn("key*, full", text)
        self.assertEqual(calls, [])
        self.assertEqual(_call(tools, "jira_issue", {"key": "ADAS-1"}), "ок")


class McpNarrow(unittest.TestCase):
    def test_big_mr_diff_without_path_lists_files_and_fitting_ones(self):
        ch = [
            {"old_path": f"src/f{i}.cpp", "new_path": f"src/f{i}.cpp", "diff": "+x\n" * n}
            for i, n in ((1, 100), (2, 3000), (3, 50))
        ]
        with mock.patch.object(GC, "_gl", return_value=mock.Mock(changes=lambda mr: ch)):
            out = M._mr_diff({"mr": "g/p!1"})
            one = M._mr_diff({"mr": "g/p!1", "path": "f2"})
        self.assertIn("файлы (3)", out)
        self.assertIn("src/f2.cpp", out)
        self.assertIn("+++ src/f1.cpp", out)  # маленький — целиком
        self.assertNotIn("+++ src/f2.cpp", out)  # большой — только в списке
        self.assertIn("path=<файл>", out)
        self.assertIn("+++ src/f2.cpp", one)  # path — как раньше, целиком

    def test_grep_is_capped_by_chars(self):
        hits = [("a.cpp", i, "x" * 300) for i in range(100)]
        with mock.patch.object(GC, "_gl", return_value=mock.Mock(grep=lambda *a: hits)):
            out = M._gitlab_grep({"project": "g/p", "query": "x"})
        self.assertLess(len(out), M.GREP_CHARS + 200)
        self.assertIn("ещё", out)

    def test_build_check_red_lists_failed_tests_and_caps_excerpt(self):
        log = "\n".join(
            ["[ RUN      ] T.A"]
            + ["noise"] * 30
            + ["[  FAILED  ] T.A"]
            + [f"x.cpp:{i}: error: e" * 5 for i in range(400)]
        )
        with (
            mock.patch("orchestrator.core.services.vcs.repo.build_ok", return_value=False),
            mock.patch("orchestrator.core.services.vcs.repo.last_build_log", return_value=log),
            mock.patch("orchestrator.core.services.vcs.repo.last_build_log_path", return_value="/l.log"),
            mock.patch("subprocess.run", return_value=mock.Mock(stdout="git@h:adas/x.git\n")),
            mock.patch("os.path.isdir", return_value=True),
        ):
            out = M._build_check({"path": "/workspace/atom/.orc/x"})
        self.assertIn("упали тесты: T.A", out)
        self.assertLess(len(out), 5600)


class Cheatsheet(unittest.TestCase):
    def test_file_matches_tools(self):
        with open(os.path.join(ROOT, "config", "opencode", "mcp_cheatsheet.md"), encoding="utf-8") as f:
            self.assertEqual(
                f.read(),
                mcp_cheatsheet.render(),
                "обнови: python3 -m orchestrator.core.mcp.cheatsheet > config/opencode/mcp_cheatsheet.md",
            )

    def test_in_opencode_instructions(self):
        with open(os.path.join(ROOT, "deploy", "opencode-agents.json"), encoding="utf-8") as f:
            self.assertTrue(any(i.endswith("mcp_cheatsheet.md") for i in json.load(f)["instructions"]))


class AgentPermissions(unittest.TestCase):
    def test_no_escape_from_workspace(self):
        """26.11 (ревью): `git grep -O<команда>`, `git diff --no-index <файл>`, глоб `tokens.jso?` и /proc/1/environ
        проходили shell-права; у reader/chat не было external_directory deny."""
        import fnmatch

        with open(os.path.join(ROOT, "deploy", "opencode-agents.json"), encoding="utf-8") as f:
            agents = json.load(f)["agent"]

        def allowed(rules, cmd):  # opencode: последнее совпадение выигрывает
            verdict = "deny"
            for pat, v in rules.items():
                if fnmatch.fnmatchcase(cmd, pat):
                    verdict = v
            return verdict == "allow"

        for name, a in agents.items():
            perm = a["permission"]
            self.assertEqual(perm["external_directory"].get("*"), "deny", name)
            for cmd in (
                "git grep -O'sh -c id' x",
                "git grep -nOsh x",
                "git diff --no-index /dev/null /etc/x",
                "git log --output=/tmp/x",
                "git blame --contents /etc/x f",
                "cat /proc/1/environ",
                "cat ~/.services_data_cache/tokens.json",
                "cat ../config/secrets.env",
                "rg --pre sh x .",
            ):
                self.assertFalse(allowed(perm["bash"], cmd), f"{name}: {cmd}")
            self.assertTrue(allowed(perm["bash"], "git log --oneline -5"), name)


if __name__ == "__main__":
    unittest.main()


class McpJiraIssue(unittest.TestCase):
    """28.11: после нарезки orcgitlab jira_issue падал NameError JIRA_DESC_CAP (константы, заданные кортежем, не
    перенеслись) — модель в треде писала «jira_issue падает с внутренней ошибкой»."""

    def test_issue_with_comments_and_long_description(self):
        it = {
            "key": "ADAS-1",
            "summary": "s",
            "status": "Backlog",
            "assignee": "me",
            "description": "x" * 9000,
            "comments": [{"at": "2026-11-28T00:00:00", "author": f"u{i}", "body": "b"} for i in range(12)],
        }
        with mock.patch.object(GC, "_jira", return_value=mock.Mock(issue=lambda key: it)):
            out = M.TOOLS["jira_issue"][3]({"key": "ADAS-1"})
        self.assertIn("ADAS-1", out)
        self.assertIn("ранних комментариев 4 не показано", out)
