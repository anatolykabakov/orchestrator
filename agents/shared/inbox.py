"""inbox.core — общее у адаптеров входа от людей (GitLab, Jira, Mattermost): запрос, сессия, вердикты.

Адаптер (inbox/gitlab, agents/jira/comments, agents/chat/mm) опрашивает свой источник, дедупит и знает, куда отвечать;
ход модели — по промпту ИСТОЧНИКА (тексты не трогаем, docs/archive/inbox_restructure_plan.md). Здесь только то,
что у них действительно одинаково:
  Request      — запрос {source, author, mine, text, ticket, mr, reply_to, dedup_key};
  session_for  — тикет (и MR не чужой) → сессия ЗАДАЧИ opencode.session.<тикет>, иначе — сессия треда;
  by_n         — пункты триажа {items: [{n, …}]} → {n: пункт};
  to_human     — вердикт human: «❗ к тебе: <ссылка> — <почему>» в канал, один раз на состояние;
  seen / mark  — дедуп в ledger (dry не мутирует);
  limit        — лимит источника: <секция>.<имя> → inbox.<имя> → умолчание.
"""

from __future__ import annotations

from orchestrator.agents.shared.session import session_key

ANSWER, WORK, HUMAN, IGNORE = "answer", "work", "human", "ignore"


def session_for(ticket: str, mr: dict | None, thread: str) -> tuple[str, bool]:
    """Ключ сессии запроса → (ключ, это сессия задачи). Тикет и MR не чужой → сессия задачи; иначе — thread
    (ключ сессии треда/MR, его строит адаптер: у каждого источника свой, они уже в ledger). 27.11 (ревью): без
    dataclass Request — его поля author/mine/raw никто не читал."""
    if ticket and (mr is None or mr.get("mine")):
        return session_key(mr, ticket), True
    return thread, False


def by_n(data: dict | None, norm=None) -> dict:
    """{items: [{n: 1|"#1", …}]} → {1: пункт} (norm — нормализация пункта); мусорные n пропускаются."""
    out = {}
    for it in (data or {}).get("items") or []:
        try:
            out[int(str(it.get("n", "")).lstrip("#"))] = norm(it) if norm else it
        except ValueError:
            continue
    return out


def to_human(ctx, target: dict, link: str, why: str, once: str) -> None:
    """Вердикт human: в источник не пишем, владельцу — строка «❗ к тебе» (once — не повторять)."""
    ctx.report(target, f"❗ к тебе: {link} — {why}", once=once)


def seen(ctx, kind: str, key: str) -> bool:
    return bool(key) and ctx.ledger.done(kind, key)


def mark(ctx, kind: str, *keys: str) -> None:
    """Пометить обработанным — только live: dry не мутирует дедуп (иначе засорит следующий live)."""
    if ctx.dry_run:
        return
    for k in keys:
        if k:
            ctx.ledger.mark(kind, k)


def limit(ctx, section: str, name: str, default: int) -> int:
    """Лимит источника: своя секция (gitlab_comments.max_fixes_per_mr) → общий inbox.<имя> → умолчание."""
    v = ctx.settings.get(f"{section}.{name}")
    if v is None:
        v = ctx.settings.get(f"inbox.{name}", default)
    return int(v)
