"""Джоба open-items: единицы работы с открытыми пунктами → проверка, закрытие, реакции → отчёт."""

from __future__ import annotations

import collections

from orchestrator.services import units
from orchestrator.agents.care.tickets.open_items.checks import check_one, done_tickets, stale
from orchestrator.agents.care.tickets.open_items.react import maybe_resume, nudge, run_daemon
from orchestrator.agents.care.tickets.open_items.store import UNMERGED, add, close, from_needs, items, open_list, park


def select(ctx, _p):
    """Единицы работы с открытыми пунктами; заодно — перенос прежних пререквизитов и ожиданий (wait)."""
    for unit, old in units.scan(ctx.ledger, "prereqs").items():
        for p in (old or {}).get("items") or []:
            if not p.get("done_at"):
                add(
                    ctx,
                    unit,
                    p.get("type", "manual"),
                    p.get("ref", ""),
                    p.get("what", ""),
                    who=p.get("who", ""),
                    src=p.get("source", "prereqs"),
                    blocks=True,
                )
        units.put(ctx.ledger, unit, "prereqs", None, dry=ctx.dry_run)
    for unit, w in units.scan(ctx.ledger, "wait").items():
        if isinstance(w, dict) and w.get("needs") and not items(ctx.ledger, unit):
            from_needs(ctx, unit, w["needs"], source="wait")
    out = [
        {"unit": u}
        for u, v in units.scan(ctx.ledger, "open").items()
        if isinstance(v, dict) and any(not p.get("closed_at") for p in v.get("items") or [])
    ]
    closed = done_tickets(ctx, [x["unit"] for x in out])
    for x in out:
        if x["unit"] in closed:
            x["ticket_done"] = True
    ctx.log.info(f"open_items: работ с открытыми пунктами — {len(out)}")
    return out


def check(ctx, item: dict) -> dict:
    """Пункты одной единицы работы. Правила — в порядке проверки:

    * тикет закрыт в Jira — все пункты сняты, ждать и напоминать нечего, задачу не продолжаем;
    * хвост, которому ждать нечего (stale), — снят, задачу этим не продолжаем;
    * MR, которого ждала задача, закрыли без мержа — пункт НЕ закрыт (держит задачу), продолжения нет, мне «к тебе»;
    * шаги «демон» — в работу сам (рамки autonomy.self_steps, ≤ 2 попыток), висящее — напоминание;
    * закрылись блокирующие и других блокирующих нет — продолжение задачи в очередь (maybe_resume).
    → {unit, status: ticket_done | unmerged | resumed | checked, closed, started, resumed}."""
    unit = item["unit"]
    if item.get("ticket_done"):
        rows = open_list(ctx.ledger, unit)
        for p in rows:
            close(ctx, unit, p["id"], "тикет закрыт")
        return {**_result(unit, "ticket_done", len(rows)), "ticket_done": True}
    closed, blocking, dead = _check_items(ctx, unit)
    started = run_daemon(ctx, unit)
    nudge(ctx, unit)
    if dead:
        _report_unmerged(ctx, unit, dead)
        return _result(unit, "unmerged", closed, started)
    resumed = maybe_resume(ctx, unit, blocking) if blocking else False
    return _result(unit, "resumed" if resumed else "checked", closed, started, resumed)


def _check_items(ctx, unit: str) -> tuple[int, list[str], list[str]]:
    """Проверка открытых пунктов по виду → (закрыто, закрытые блокирующие «что — заметка», MR закрыты без мержа)."""
    closed, blocking, dead = 0, [], []
    old = stale(ctx, unit)
    for p in open_list(ctx.ledger, unit):
        if p.get("dead"):  # MR закрыт без мержа — ждёт решения человека, не перепроверяем
            continue
        if p["id"] in old:  # хвост, которому ждать нечего: снимаем, задачу этим не продолжаем
            close(ctx, unit, p["id"], old[p["id"]])
            closed += 1
            continue
        note = check_one(ctx, unit, p)
        if note and note == UNMERGED and p.get("blocks"):
            park(ctx, unit, p["id"], note)  # не закрываем: открытый блокирующий пункт держит задачу
            dead.append(f"{p['what']} ({p['ref']})")
        elif note:
            close(ctx, unit, p["id"], note)
            closed += 1
            if p.get("blocks"):
                blocking.append(f"{p['what']} — {note}")
    return closed, blocking, dead


def _report_unmerged(ctx, unit: str, dead: list[str]) -> None:
    # 28.11 (ревью сессий 26.11, ADAS-55324 🔴): MR, которого ждала задача, закрыли без мержа — пункт считался
    # выполненным, task.resume шёл дальше по плану поверх несуществующей правки. Ждать нечего, но и продолжать
    # без решения человека нельзя: пункт остаётся открытым и блокирующим (owner «я»), задача не продолжается ни
    # от этого, ни от другого события (ревью 28.11: закрытый пункт пропускал resume по следующему пункту),
    # мне — «к тебе»; закрыть пункт — моя отметка из чата.
    ctx.report(
        unit,
        f"❗ к тебе: {unit} ждала MR, который закрыли без мержа: {'; '.join(dead)[:300]} — "
        "продолжение не ставлю; переоткрой MR или скажи, как дальше",
        once=f"open_items.unmerged:{unit}:{'|'.join(dead)[:120]}",
    )


def _result(unit: str, status: str, closed: int, started: int = 0, resumed: bool = False) -> dict:
    return {"unit": unit, "status": status, "closed": closed, "started": started, "resumed": resumed}


def report(ctx, results):
    results = [r for r in results if isinstance(r, dict)]
    ctx.log.info(
        f"open_items готово: работ {len(results)}, закрыто {sum(r['closed'] for r in results)}, "
        f"демон взял {sum(r['started'] for r in results)}, продолжено {sum(1 for r in results if r.get('resumed'))} | "
        + " ".join(f"{k}={v}" for k, v in collections.Counter(r.get("status", "?") for r in results).items())
    )
    return {"units": len(results)}
