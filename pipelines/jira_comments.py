"""Комментарии людей в моих тикетах Jira — ответ в тикет или работа.

    wake / полный обход -> тикеты с новыми комментариями -> cap (остаток — снова в wake)
      -> (на тикет, под локом сессии задачи: reader: answer / fix / read / human / ignore
            -> ответ в тикет · fix, read -> очередь work · human -> мне) -> отчёт

- словарь решений общий с чатом и тредами GitLab (agents/shared/act.VERDICTS);
- идёт task.run по тикету — не висим на локе, тикет — следующим прогоном.
"""

from orchestrator.agents.jira import comments as jira
from orchestrator.core import ForEach, Limit, registry

jira_comments = registry.pipeline(
    "jira_comments",
    [
        jira.poll,
        Limit("jira_comments.max_tickets_per_run", 3, rest=jira.wake_rest),
        ForEach(jira.handle_one, on_error="collect"),
        jira.report,
    ],
    "Комментарии в моих тикетах Jira: ответ в тикет, работа в очередь",
)
