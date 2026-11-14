"""Мои тикеты и MR задачи по ключу с кэшем в ledger — общие для jira-comments, task-review, analysis-review,
jira-close и дайджеста (раньше каждая джоба опрашивала Jira и GitLab сама).

Поиск MR по ключу у GitLab с жёстким лимитом: обе джобы на каждом тике перебирают все мои тикеты
(~20) и упирались в 429. Кэш — state `ticket_mrs.<тикет>` на jira_close.mrs_cache_s (по умолчанию 10 мин):
свежесть MR в пределах тика им не нужна (ревью и закрытие — раз в 30–60 мин).
"""

from __future__ import annotations

import json
import time


def all_mrs(ctx, key: str) -> list[dict]:
    ttl = float(ctx.settings.get("jira_close.mrs_cache_s", 600))
    skey = f"ticket_mrs.{key}"
    try:
        got = json.loads(ctx.ledger.get_state(skey, "") or "{}")
    except ValueError:
        got = {}
    if got and time.time() - float(got.get("at", 0)) < ttl:
        return got.get("mrs") or []
    mrs = ctx.services.gitlab.mrs_for_ticket(key, state="all") or []
    if not ctx.dry_run:
        ctx.ledger.set_state(skey, json.dumps({"at": time.time(), "mrs": mrs}, ensure_ascii=False))
    return mrs


def my_tickets(ctx) -> list[dict]:
    """Мои незакрытые тикеты (jira.poll) с кэшем jira_close.tickets_cache_s (по умолчанию 5 мин) в state
    my_tickets. Jira недоступна — исключение, как у самого poll (вызывающий решает, пропустить ли тик)."""
    ttl = float(ctx.settings.get("jira_close.tickets_cache_s", 300))
    try:
        got = json.loads(ctx.ledger.get_state("my_tickets", "") or "{}")
    except ValueError:
        got = {}
    if got and time.time() - float(got.get("at", 0)) < ttl:
        return got.get("tickets") or []
    tickets = ctx.services.jira.poll() or []
    if not ctx.dry_run:
        ctx.ledger.set_state("my_tickets", json.dumps({"at": time.time(), "tickets": tickets}, ensure_ascii=False))
    return tickets
