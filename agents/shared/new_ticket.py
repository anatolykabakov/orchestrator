"""Завести тикет на меня — общий путь чата (agents/chat/actions.make_ticket) и тредов MR (autofix: поле ticket)."""

from __future__ import annotations

from orchestrator.core.services import identity


def for_me(ctx, summary: str, description: str) -> tuple[str, bool]:
    """Создать задачу (inbox.ticket_project/type/fields) и назначить на меня → (ключ, назначилась ли)."""
    jira = ctx.services.jira
    project = ctx.settings.get("inbox.ticket_project", "ADAS") or "ADAS"
    itype = ctx.settings.get("inbox.ticket_type", "Task") or "Task"
    extra = ctx.settings.get("inbox.ticket_fields", {}) or {}  # обязательные поля проекта (ADAS: Team)
    key = (
        jira.create(project, itype, summary, description, extra=extra)
        if extra
        else jira.create(project, itype, summary, description)
    )
    if not key:
        raise RuntimeError("Jira не вернула ключ тикета")
    try:
        jira.assign(key, identity.login())
        return key, True
    except Exception as e:  # noqa: BLE001 — тикет есть, назначение вторично
        ctx.log.warn(f"{key}: не назначился ({type(e).__name__}: {e})"[:200])
        return key, False


def url(key: str) -> str:
    return f"{identity.jira_url().rstrip('/')}/browse/{key}"
