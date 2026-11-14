"""MR задачи по ключу тикета (все состояния) с кэшем в ledger — общий для jira-close и task-review.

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
