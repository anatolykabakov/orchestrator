#!/usr/bin/env python3
"""stdio-MCP с нашими GitLab/Jira-примитивами для opencode-агентов.

opencode нативно читает/грепает только локальный чекаут. Эти тулзы дают то, чего ему не
достать: статус/трейс CI, дифф/мета MR и — главное — чтение кода ЗАВИСИМОСТИ в ПРАВИЛЬНОЙ
версии (gitlab_file/gitlab_grep по точному ref), а не dev-чекаута соседней репы.

Запуск (регистрируется в opencode): python3 orchestrator/agents/mcp/gitlab.py
Протокол: JSON-RPC 2.0, newline-delimited (initialize / tools/list / tools/call).

Инструменты — по доменам в agents/mcp/gitlab_tools/ (ci, code, git, jira, facts, aw, orc; общее — common);
здесь — таблица TOOLS и запуск сервера. Прежние имена (M._gl, M._mr_diff…) — через __getattr__.
"""

from __future__ import annotations

import importlib
import os
import sys

sys.path.insert(0, os.path.expanduser("~/atom"))  # чтобы импортировать orchestrator вне cwd

from orchestrator.agents.mcp.server import serve  # noqa: E402
from orchestrator.agents.mcp.gitlab_tools import ci, code, confluence, files, git, jira, facts, aw, orc  # noqa: E402

TOOLS = {
    **ci.TOOLS,
    **code.TOOLS,
    **git.TOOLS,
    **jira.TOOLS,
    **confluence.TOOLS,
    **files.TOOLS,
    **facts.TOOLS,
    **aw.TOOLS,
    **orc.TOOLS,
}

_WHERE = {
    "_GL": "common",
    "_JIRA": "common",
    "_gl": "common",
    "_facts": "common",
    "_load_secrets": "common",
    "_jira": "common",
    "_STR": "common",
    "_NUM": "common",
    "_ci_health": "ci",
    "_ci_trace": "ci",
    "_ci_job_play": "ci",
    "_NOISE": "code",
    "MR_DIFF_CAP": "code",
    "MR_DIFF_SOFT": "code",
    "GREP_CHARS": "code",
    "_cap_lines": "code",
    "_mr_diff": "code",
    "_gitlab_file": "code",
    "GROUP_GREP_S": "code",
    "_gitlab_grep": "code",
    "_gitlab_projects": "code",
    "_gitlab_tree": "code",
    "_gitlab_mrs": "code",
    "_mrs_for_ticket": "code",
    "_mr_info": "code",
    "_mr_discussions": "code",
    "_create_mr": "code",
    "_GIT_READ": "git",
    "_GIT_BAD": "git",
    "_BRANCH_LIST": "git",
    "_BRANCH_VAL": "git",
    "_git_args_bad": "git",
    "_git_read": "git",
    "GIT_READ_CAP": "git",
    "_MISSING_REV": "git",
    "REFRESH_S": "git",
    "_refresh_remote": "git",
    "_fetch_missing": "git",
    "_jira_search": "jira",
    "_clip": "jira",
    "_jira_issue": "jira",
    "_aw_publishers": "aw",
    "_aw_src": "aw",
    "_aw_passport": "aw",
    "_aw_status": "aw",
    "_orc_ctx": "orc",
    "_ride_branch": "orc",
    "_netbird": "orc",
    "_build_check": "orc",
}


def __getattr__(name: str):
    mod = _WHERE.get(name)
    if mod is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(f"orchestrator.agents.mcp.gitlab_tools.{mod}"), name)


def _tool_list(tools=None):
    from orchestrator.agents.mcp.server import tool_list

    return tool_list(TOOLS if tools is None else tools)


def main():
    serve(TOOLS, "orc-gitlab")


if __name__ == "__main__":
    main()
