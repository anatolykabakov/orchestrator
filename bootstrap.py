"""Composition root: собрать settings/services/ledger/runner. Движок исполнения — opencode.

live=True → реальные источники (GitLab/Jira/Mattermost) + OpencodeService на локальном qwen.
Офлайн (тест/демо) → фейки источников + FakeOpencode (ИИ-движок не дёргаем).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from types import SimpleNamespace

from .core import Context, Ledger, Logger, Settings
from .core import registry
from orchestrator.services.fakes import FakeGitlab, FakeJira, FakeMattermost
from orchestrator.services.runbooks import Runbooks
from orchestrator.services.engines.opencode import FakeOpencode

_HERE = os.path.dirname(__file__)


@dataclass
class Environment:
    settings: Settings
    services: SimpleNamespace
    ledger: Ledger
    log: Logger

    def ctx_factory(self, run_id: str, dry_run: bool) -> Context:
        return Context(
            settings=self.settings,
            services=self.services,
            ledger=self.ledger,
            log=self.log,
            dry_run=dry_run,
            run_id=run_id,
        )


def build_environment(
    state_dir: str,
    quiet: bool = False,
    live: bool = False,
    gitlab=None,
    jira=None,
    opencode=None,
    verbose: bool = False,
) -> Environment:
    log = Logger(quiet=quiet, logfile=os.path.join(state_dir, "orchestrator.log"))
    os.makedirs(os.path.join(state_dir, "traces"), exist_ok=True)  # трейсы сессий opencode (агенты пишут сюда)
    from .services.identity import settings as _settings

    settings = _settings()  # settings.yaml + settings.local.yaml — один загрузчик на весь код
    ledger = Ledger(os.path.join(state_dir, "ledger.sqlite3"))
    from .core.settings import validate

    for problem in validate(settings):
        log.warn(problem)
    from .core import slots

    slots.configure(
        settings.get("loop.model_slots", 1), settings.get("loop.model_slots_background")
    )  # ходов модели одновременно на процесс

    if live:
        from orchestrator.services.gitlab_api.live import GitlabLive
        from orchestrator.services.integrations.jira import JiraLive
        from orchestrator.services.integrations.mattermost import MattermostLive
        from orchestrator.services.engines.opencode import OpencodeService
        from orchestrator.services.vcs.git import GitService

        qmodel = settings.get("qwen.model", "halogen-qwen3.8-flash-next")
        gitlab = gitlab or GitlabLive()
        jira = jira or JiraLive()
        mattermost = MattermostLive()
        opencode = opencode or OpencodeService(
            model=settings.get("coder.opencode_model", f"local-server/{qmodel}"),
            timeout=int(settings.get("coder.timeout", 3000)),
            log=log,
            server=bool(settings.get("opencode.server", False)),
            server_port=int(settings.get("opencode.server_port", 49480)),
            effort=settings.get("opencode.effort") or {},
        )
        git = GitService(settings, gitlab, log=log)
        from .agents import editor
        from .services import disclosure

        # редактор перед публикацией в GitLab / Jira (settings editor.*): короткий ход «перепиши для человека»
        disclosure.POLISH = editor.make(settings, opencode)
        from orchestrator.services.engines.claude_code import ClaudeCodeService

        # второй движок ходов (роутер: settings engines.<юзкейс>; Claude Code по подписке `claude`)
        claude = ClaudeCodeService(
            model=settings.get("claude.model") or None,
            timeout=int(settings.get("coder.timeout", 3000)),
            log=log,
        )
        # engines.default: claude — и прямые ctx.services.opencode (чат MM, gitlab-chat, дайджест, backlog…) на Claude:
        # хоста без opencode/qwen иначе отвечали людям «модель не ответила» (04.12, adas-zomb-4)
        if settings.get("engines.default") == "claude":
            opencode = claude
    else:
        gitlab = gitlab or FakeGitlab()
        jira = jira or FakeJira()
        mattermost = FakeMattermost()  # офлайн: опросы пусто, отправки записываются — джобам не нужно проверять None
        opencode = opencode or FakeOpencode()
        git = None
        claude = None

    services = SimpleNamespace(
        opencode=opencode,  # движок по умолчанию — ctx.services.opencode
        claude=claude,  # второй движок; выбор по юзкейсу — taskctx.engine(ctx, usecase)
        git=git,  # одноразовые worktree'ы — ctx.services.git
        gitlab=gitlab,
        jira=jira,
        mattermost=mattermost,
        runbooks=Runbooks(settings.get("runbooks", {}), base_dir=_HERE),
        usecase_runbooks=Runbooks(settings.get("usecase_runbooks", {}), base_dir=_HERE),
    )
    registry.load_all("orchestrator.agents")
    return Environment(settings, services, ledger, log)


def _read(path: str) -> str:
    if not os.path.exists(path):
        return ""
    with open(path, encoding="utf-8") as f:
        return f.read()
