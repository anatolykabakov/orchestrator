"""«@qwen …» в тредах GitLab — ответ в тот же тред.

    треды с @qwen (дедуп mr#тред#последняя реплика) -> cap
      -> (на тред: сессия задачи в моём MR с тикетом, иначе сессия треда -> reader: ответ + действия) -> отчёт

- действия — те же возможности, что у чата MM (agents/chat/actions), отчёт — по адресу треда (agents/shared/status);
- свои ответы помечены и не двигают состояние треда — не будят сами себя.
"""

from orchestrator.agents.chat import gitlab_chat as GC
from orchestrator.core import ForEach, Limit, registry

gitlab_chat = registry.pipeline(
    "gitlab_chat",
    [GC.chat_poll, Limit("gitlab_chat.max_per_run", 2), ForEach(GC.chat_one, on_error="collect"), GC.chat_report],
    "@qwen в тредах GitLab: ответ в тред, действия как у чата",
)
