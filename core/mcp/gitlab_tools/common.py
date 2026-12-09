"""Общее инструментов orcgitlab: клиенты GitLab/Jira/фактов (ленивые, один на процесс MCP), секреты, типы схем."""

from __future__ import annotations

import os
from orchestrator import paths

_GL = None


_JIRA = None


def _gl():
    global _GL
    if _GL is None:
        from orchestrator.core.services.gitlab_api.live import GitlabLive

        _GL = GitlabLive()
    return _GL


def _facts():
    from orchestrator.core.services import facts

    return facts


def _load_secrets() -> None:
    """Пароли — не из окружения opencode (оттуда их убрали, core/services/engines/opencode._env), а из config/secrets.env:
    MCP — отдельный процесс, модели файл закрыт правами агентов (deploy/opencode-agents.json)."""
    path = os.path.join(paths.ROOT, "config", "secrets.env")
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                k, sep, v = ln.strip().partition("=")
                if sep and k and not k.startswith("#") and k not in os.environ:
                    os.environ[k] = v.strip().strip('"').strip("'")
    except OSError:
        pass


def _jira():
    global _JIRA
    if _JIRA is None:
        from orchestrator.core.services.integrations.jira import JiraLive

        _load_secrets()

        _JIRA = JiraLive()
    return _JIRA


_CONFLUENCE = None


def _confluence():
    global _CONFLUENCE
    if _CONFLUENCE is None:
        from orchestrator.core.services.integrations.confluence import ConfluenceLive

        _load_secrets()  # тот же пароль, что у Jira (ATOM_ATLASSIAN_PASSWORD)
        _CONFLUENCE = ConfluenceLive()
    return _CONFLUENCE


_MM = None


def _mm():
    global _MM
    if _MM is None:
        from orchestrator.core.services.integrations.mattermost import MattermostLive

        _load_secrets()  # токены — в ~/.services_data_cache (TokenStore); пароль — на случай перелогина
        _MM = MattermostLive()
    return _MM


_STR = {"type": "string"}


# 26.11 (проверка ревью сессий 25.11): gitlab_file({start: 262}) отклонялся валидатором opencode «start: Expected
# string» — модель тратила шаг на повтор со строкой (!130, 55322). Номер строки — числом или строкой.
_NUM = {"anyOf": [{"type": "integer"}, {"type": "string"}]}
