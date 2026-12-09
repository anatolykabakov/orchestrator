"""Кто я — одно место для личных значений (логин, канал, автор коммитов демона).

Читается из config/settings.yaml (+ settings.local.yaml, + ORC_*), без контекста демона: этим пользуются
и MCP-серверы (отдельные процессы), и сторож на хосте.
"""

from __future__ import annotations

from orchestrator import paths
import os
import re
from functools import lru_cache

SECRET_ENV = re.compile(r"PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|PRIVATE_KEY|_PAT(?:\b|_)|CREDENTIAL", re.I)


def safe_env(**extra) -> dict:
    """Окружение для того, что запускает или читает модель (opencode, сборки и тесты её правки, git): без паролей и
    токенов демона. 27.11 (ревью): сборка запускала тесты модели с ATOM_*_PASSWORD в окружении, лог сборки читает модель.
    """
    return {**{k: v for k, v in os.environ.items() if not SECRET_ENV.search(k)}, **extra}


_HERE = paths.ROOT


@lru_cache(maxsize=1)
def settings():
    from orchestrator.core.settings import load_settings

    texts = []
    for name in ("settings.yaml", "settings.local.yaml"):
        p = os.path.join(_HERE, "config", name)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                texts.append(f.read())
    return load_settings(*texts)


def login() -> str:
    """Логин в GitLab/Jira/Mattermost (user.login)."""
    return str(settings().get("user.login", "") or "")


def notify_channel() -> str:
    return str(settings().get("notify.channel", "") or "")


def git_author() -> tuple[str, str]:
    """Автор коммитов демона в продуктовых репах (git.author_name / git.author_email)."""
    s = settings()
    return (str(s.get("git.author_name", "orchestrator")), str(s.get("git.author_email", "orc@atom.team")))


def gitlab_url() -> str:
    return "https://" + str(settings().get("gitlab.host", "gitlab.int.e-kama.com"))


def jira_url() -> str:
    return str(settings().get("jira.url", "https://jira.e-kama.com")).rstrip("/")
