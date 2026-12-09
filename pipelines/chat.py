"""Мои @qwen в Mattermost — ответ тредом, работа — в очередь.

    новые @qwen (дедуп post_id) -> cap -> (на просьбу: сессия треда/задачи -> reader: ответ + блок действий
        -> действия по возможностям: do / fix / pin / ride_merge / wait / pause … -> ответ в тред) -> отчёт

- приоритетная джоба (loop.priority_jobs): слот модели ей не занимают фоновые ходы — ответ не ждёт кодера;
- длинное (анализ, правка, задача) — не здесь: задание в очередь work, в треде «взял», итог придёт туда же;
- что разрешено — решает код по автору и рамкам автономии (agents/capabilities, agents/shared/act.policy), не модель.
"""

from orchestrator.agents.chat import mm
from orchestrator.core import ForEach, Limit, registry

chat = registry.pipeline(
    "chat",
    [mm.poll, Limit("chat.max_per_run", 5), ForEach(mm.handle_one, on_error="collect"), mm.report],
    "Мои @qwen в Mattermost: ответ тредом, действия, работа в очередь",
)
