"""inbox — вход от людей: адаптеры источников поверх общего ядра (core) и очередь фоновой работы (queue).

  gitlab — треды ревью в моих MR (пайплайн gitlab_comments) и «@qwen» в них (gitlab_chat);
  jira   — комментарии людей в моих тикетах (jira_comments);
  mm     — @qwen в Mattermost (chat): вопрос — ответ сразу, «похоже на работу» — в очередь work;
  queue  — очередь work в ledger, джоба work без приоритета на слот модели.
Схема — docs/archive/inbox_restructure_plan.md. Импорт пакета регистрирует пайплайны в реестре (имена прежние —
джобы и ledger их знают).
"""

from orchestrator.agents.inbox import (
    core,
    follow,
    gitlab,
    jira,
    mention,
    mm,
    queue,
)  # noqa: F401 — регистрация в реестре
