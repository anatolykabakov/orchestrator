"""Чат MM — задания очереди work: задача по тикету (итог в тред), дайджест и описание MR по команде. Разрез mm.py по задачам — 27.11, ревью."""

from __future__ import annotations


from orchestrator.services import identity

from orchestrator.agents.inbox import queue
from orchestrator.agents.inbox.act import TASK_KIND
from orchestrator.agents.inbox.mm_base import (  # noqa: F401
    _query,
    _reply,
    _short,
    root_of,
)
from orchestrator.agents.inbox.mm_actions import (  # noqa: F401
    _mr_link,
)

DESCRIBE_KIND = "chat.describe"


DIGEST_KIND = "chat.digest"




@queue.handler(DESCRIBE_KIND)
def run_describe(ctx, msg) -> dict:
    from orchestrator.agents.care.mr.precheck import describe

    text = describe(ctx, msg["mr"])
    _reply(ctx, msg, text)
    return {"post": msg["post_id"]}




@queue.handler(DIGEST_KIND)
def run_digest(ctx, msg) -> dict:
    """«@qwen digest»: тот же дайджест, что утром (сбор, статусы задач, текст), — ответом в тред, не в канал."""
    from orchestrator.agents.reports.digest import _collect, compose, narrate

    text, _ = compose(ctx, narrate(ctx, _collect(ctx)))
    _reply(ctx, msg, text)
    return {"post": msg["post_id"], "chars": len(text)}




def _request_with_thread(ctx, msg) -> str:
    """Просьба + мои уточнения в том же треде ПОСЛЕ неё (до старта/повтора хода): «тут предлагаю переводить
    tsr/tlr на контейнер…» без @qwen раньше не доходило до задачи (ADAS-52487)."""
    query = _query(ctx, msg)
    mm = getattr(ctx.services, "mattermost", None)
    root = root_of(msg)
    try:
        posts = mm.thread(root) if hasattr(mm, "thread") else []
    except Exception:  # noqa: BLE001
        return query
    from orchestrator.services.disclosure import is_ai

    me = getattr(mm.me(), "username", "") if hasattr(mm, "me") else ""
    t0 = next((p["at"] for p in posts if p["post_id"] == msg["post_id"]), 0)
    extra = [
        p["text"].strip()
        for p in posts
        if p["at"] > t0 and (not me or p.get("author") == me) and not is_ai(p["text"]) and "@qwen" not in p["text"]
    ]
    return query + (
        "\n\nУточнения владельца в треде (после просьбы):\n" + "\n".join(f"- {x}" for x in extra) if extra else ""
    )




def _done(r: dict) -> bool:
    return bool(r.get("mr")) or str(r.get("status") or "").startswith(("запушено", "dry"))




def _task_summary(key: str, details: list[dict], commented: bool = True) -> str:
    """Итог задачи в тред — коротко: MR по репам и сколько правок в каждом, что не сделано и почему (по репам).
    Список шагов (1.1…1.11) — в описании MR и комментарии тикета; в треде он дублировал (просьба 16.11).
    26.11 (ревью сессий): «не сделано: 9 — подробности в тикете», а в тикет ничего не ушло, и причины («нет
    чекаута», «нет verify») владелец искал в Jira — теперь причины здесь, ссылка — только если комментарий ушёл."""
    mrs, skipped, why = {}, 0, {}
    for r in details:
        if r.get("mr") and _done(r):
            mrs[r["mr"]] = mrs.get(r["mr"], 0) + 1
        elif r.get("repo") and not _done(r):
            skipped += 1
            why.setdefault(r["repo"].rsplit("/", 1)[-1], str(r.get("status") or "не сделан")[:140])
    head = (
        f"{key} — MR: " + ", ".join(f"{_mr_link(m)} ({n} {_plural(n)})" for m, n in mrs.items())
        if mrs
        else f"{key} — MR не открыты"
    )
    if not skipped:
        return head
    reasons = "; ".join(f"{repo} — {st}" for repo, st in why.items())
    link = f" (итог — в [тикете]({identity.jira_url().rstrip('/')}/browse/{key}))" if commented else ""
    return head + f"; не сделано: {skipped} — {reasons}{link}"




def _plural(n: int) -> str:
    return (
        "правка"
        if n % 10 == 1 and n % 100 != 11
        else "правки" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "правок"
    )




@queue.handler(TASK_KIND)
def run_task(ctx, msg) -> dict:
    """Задание task.run: пайплайн task по тикету (те же код и промпты, что `orc run task --ticket`), итог — в тред:
    коротко — MR по репам, сколько правок, что ждём."""
    from orchestrator.agents.task import task_one

    key = msg["ticket"]
    req = msg.get("request") or _request_with_thread(ctx, msg)
    out = task_one(ctx, {"id": key, "request": req, "change": bool(msg.get("change"))}) or {}
    details = out.get("details") or []
    if any(r.get("repo") for r in details):
        text = _task_summary(key, details, bool(out.get("commented")))
        if out.get("needs"):  # шаг отложен до зависимости (MR/тег) — одна строка
            text += f"\nждём: {_short(out['needs'], 200)}"
    else:
        # итог — сюда же, в тред, где просили: вывод и вопросы, чтобы доуточнить здесь и продолжить
        # (раньше — «итог в комментарии тикета», а вопросы сессии до треда не доходили; ADAS-52487)
        parts = [f"{key}: шагов с правками нет."]
        if out.get("deliverable") or out.get("verdict"):
            parts.append(f"Вывод: {(out.get('verdict') or out.get('deliverable'))[:1200]}")
        if out.get("needs"):
            parts.append(f"Нужно уточнить: {out['needs'][:1500]}")
        url = f"{identity.jira_url().rstrip('/')}/browse/{key}"
        if out.get("commented"):
            parts.append(
                f"Вывод и вопросы — в [комментарии тикета]({url}). Доуточни там комментарием — подхвачу и "
                f"продолжу; или здесь: `@qwen продолжи {key}: …`"
            )
        else:
            parts.append(f"Комментарий в тикет не ушёл. Доуточни здесь: `@qwen продолжи {key}: …`")
        text = "\n\n".join(parts)
    _reply(ctx, msg, text)
    return {"post": msg["post_id"], "ticket": key, "opened": out.get("opened", 0)}
