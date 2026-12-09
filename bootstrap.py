"""Сборка окружения демона: настройки, лог, ledger, сервисы (GitLab, Jira, Mattermost, движок модели) и реестр
агентов. live=False — фейки сервисов для тестов."""

from __future__ import annotations

import os
from dataclasses import dataclass
from types import SimpleNamespace

from orchestrator.core import Context, Ledger, Logger, Settings, registry, slots
from orchestrator.core.settings import validate
from orchestrator.core.services import disclosure
from orchestrator.core.services.engines.opencode import FakeOpencode
from orchestrator.core.services.fakes import FakeGitlab, FakeJira, FakeMattermost
from orchestrator.core.services.identity import settings as load_settings
from orchestrator.core.services.runbooks import Runbooks

_HERE = os.path.dirname(__file__)


@dataclass
class Environment:
    settings: Settings
    services: SimpleNamespace
    ledger: Ledger
    log: Logger

    def ctx_factory(self, run_id: str, dry_run: bool) -> Context:
        return Context(self.settings, self.services, self.ledger, self.log, dry_run=dry_run, run_id=run_id)


def build_environment(state_dir: str, quiet: bool = False, live: bool = False) -> Environment:
    os.makedirs(os.path.join(state_dir, "traces"), exist_ok=True)  # трассы ходов модели
    log = Logger(quiet=quiet, logfile=os.path.join(state_dir, "orchestrator.log"))
    settings = load_settings()  # settings.yaml + settings.local.yaml
    for problem in validate(settings):
        log.warn(problem)
    ledger = Ledger(os.path.join(state_dir, "ledger.sqlite3"))
    slots.configure(settings.get("loop.model_slots", 1), settings.get("loop.model_slots_background"))

    services = _live_services(settings, log) if live else _fake_services()
    services.runbooks = Runbooks(settings.get("runbooks", {}), base_dir=_HERE)
    services.usecase_runbooks = Runbooks(settings.get("usecase_runbooks", {}), base_dir=_HERE)
    if live:  # редактор: ход «перепиши для человека» перед публикацией в GitLab/Jira
        from orchestrator.agents.shared import editor

        disclosure.POLISH = editor.make(settings, services.engine)

    registry.load_all()  # agents/ (обработчики, возможности) и pipelines/ — регистрируются при импорте
    return Environment(settings, services, ledger, log)


def _live_services(settings, log) -> SimpleNamespace:
    from orchestrator.core.services.gitlab_api.live import GitlabLive
    from orchestrator.core.services.integrations.jira import JiraLive
    from orchestrator.core.services.integrations.mattermost import MattermostLive
    from orchestrator.core.services.vcs.git import GitService

    gitlab = GitlabLive()
    return SimpleNamespace(
        engine=_engine(settings, log),
        git=GitService(settings, gitlab, log=log),
        gitlab=gitlab,
        jira=JiraLive(),
        mattermost=MattermostLive(),
    )


def _engine(settings, log):
    """Движок ходов модели — settings `engine`: opencode (по умолчанию) или claude (Claude Code)."""
    timeout = int(settings.get("coder.timeout", 3000))
    if settings.get("engine", "opencode") == "claude":
        from orchestrator.core.services.engines.claude_code import ClaudeCodeService

        return ClaudeCodeService(model=settings.get("claude.model") or None, timeout=timeout, log=log)
    from orchestrator.core.services.engines.opencode import OpencodeService

    return OpencodeService(
        model=settings.get("coder.opencode_model", "local-server/halogen-qwen3.8-flash-next"),
        timeout=timeout,
        log=log,
        server=bool(settings.get("opencode.server", False)),
        server_port=int(settings.get("opencode.server_port", 49480)),
        effort=settings.get("opencode.effort") or {},
    )


def _fake_services() -> SimpleNamespace:
    return SimpleNamespace(
        engine=FakeOpencode(),
        git=None,
        gitlab=FakeGitlab(),
        jira=FakeJira(),
        mattermost=FakeMattermost(),
    )


def _read(path: str) -> str:
    if not os.path.exists(path):
        return ""
    with open(path, encoding="utf-8") as f:
        return f.read()
