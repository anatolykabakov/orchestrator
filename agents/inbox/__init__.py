"""inbox — вход от людей: адаптеры источников поверх общего ядра (core) и очередь фоновой работы (queue).

  gitlab — треды ревью в моих MR (пакет по стадиям, пайплайн gitlab_comments); gitlab_chat — «@qwen» в тредах MR;
  jira   — комментарии людей в моих тикетах (jira_comments);
  mm     — @qwen в Mattermost (chat): вопрос — ответ сразу, «похоже на работу» — в очередь work;
  actions — блок действий в ответе модели обоих чатов и их исполнители; ответ — по адресу (status);
  queue  — очередь work в ledger, джоба work без приоритета на слот модели.
Схема — docs/archive/inbox_restructure_plan.md. Импорт пакета регистрирует пайплайны в реестре (имена прежние —
джобы и ledger их знают).
"""

from orchestrator.agents.inbox import (  # noqa: F401 — регистрация пайплайнов и заданий очереди
    actions,
    core,
    follow,
    gitlab,
    gitlab_chat,
    jira,
    mention,
    mm,
    mm_work,
    queue,
)
