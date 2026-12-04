"""care.tickets — задачи и тикеты: ревью полноты, ожидания (open_items), «до закрытия», закрытие, уроки."""

from orchestrator.agents.care.tickets import (  # noqa: F401 — регистрация в реестре
    analysis_review,
    task_review,
    task_wait,
    task_land,
    close,
    close_plan,
    open_items,
    ticket_mrs,
    lessons,
)
