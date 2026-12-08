"""Ревью сессий модели и бэклог доработок — выключенные джобы.

    session_audit / session_review: на что ушёл контекст -> замечания «где -> что видно -> как исправить»
    session_review_week:            повторяющиеся замечания за неделю
    backlog / backlog_daily:        замечания -> темы -> проверка по коду оркестратора
"""
from orchestrator.agents.infra import backlog as B
from orchestrator.agents.infra import session_audit as SA
from orchestrator.agents.infra import session_review as SR
from orchestrator.core import ForEach, registry

session_audit = registry.pipeline(
    "session_audit", [SA.select, ForEach(SA.one, on_error="collect"), SA.report], "Замер расхода контекста сессий"
)
session_review = registry.pipeline(
    "session_review", [SR.select, ForEach(SR.one, on_error="collect"), SR.report], "Ревью сессий модели"
)
session_review_week = registry.pipeline("session_review_week", [SR.weekly], "Повторяющиеся замечания за неделю")
backlog = registry.pipeline("backlog", [B.run], "Бэклог доработок оркестратора")
backlog_daily = registry.pipeline("backlog_daily", [B.daily], "Бэклог: сводка за день")
