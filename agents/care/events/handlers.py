"""Обработчики событий (@events.on): кого разбудить и что продолжить. Раздаёт их джоба events (раз в минуту).

mr.head            → откат пина сабмодуля (care/scenarios.check);
mr.* / ticket.*    → wake.<джоба> с ключом MR или тикета (WAKE);
mr.merged          → пререквизиты «мерж» закрыты, всё выполнено — продолжение задачи;
mr.bump            → пререквизит «пакет» закрыт; mr.pipeline — проверка «сборки пакета» сразу;
ticket.* / mr.*    → пересчёт шагов «до закрытия» (close_plan.one); ticket.gone — шаги сняты.
"""

from __future__ import annotations

import re

from orchestrator.core import events
from orchestrator.services import units


@events.on("mr.head")
def pins_on_head(ctx, ev) -> str:
    from orchestrator.agents.care.mr.scenarios import check

    mr = ev["payload"].get("mr") or {}
    if not mr.get("sha") or ctx.ledger.done("scenario.pins", f"{mr['id']}@{mr['sha']}"):
        return ""
    r = check(ctx, mr)
    return f"откатов пина {r.get('rollbacks', 0)}" if r.get("rollbacks") else ""


WAKE = {  # событие → какие джобы будить (мой MR / MR на ревью / тикет)
    "mr.head": ("precheck", "fix-pipeline", "task-review"),
    "mr.new": ("precheck", "fix-pipeline", "gitlab-comments", "task-review"),
    "mr.note": ("gitlab-comments",),
    "mr.pipeline": ("fix-pipeline",),
    "mr.merge_status": ("fix-pipeline",),
    "mr.review": ("mr-review",),
    "ticket.updated": ("jira-comments",),
    "ticket.new": ("jira-comments", "task-review"),
}


@events.on("mr.head")
@events.on("mr.new")
@events.on("mr.note")
@events.on("mr.pipeline")
@events.on("mr.merge_status")
@events.on("mr.review")
@events.on("ticket.updated")
@events.on("ticket.new")
def wake_jobs(ctx, ev) -> str:
    """Событие → джобы, которым есть что делать: MR — по его id, задача — по тикету (agents/care/wake)."""
    from orchestrator.agents.care.events import wake

    mr = (ev.get("payload") or {}).get("mr") or {}
    unit = ev.get("unit") or ""
    woke = []
    for job in WAKE.get(ev["kind"], ()):
        key = unit if job in ("task-review", "jira-comments") else mr.get("id", "")
        if job == "task-review" and not re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", key or ""):
            continue
        if key:
            wake.poke(ctx, job, key)
            woke.append(job)
    return ""


@events.on("mr.merged")
def resume_waiting(ctx, ev) -> str:
    """MR влит → пререквизиты «мерж» с этим MR закрыты (у всех задач); всё выполнено — продолжение задачи."""
    from orchestrator.agents.care.tickets import open_items as OI

    mid = (ev["payload"].get("mr") or {}).get("id") or ev["key"].split(":", 1)[-1]
    resumed = 0
    for unit in list(units.scan(ctx.ledger, "open")):
        hit = [p for p in OI.open_list(ctx.ledger, unit) if p["kind"] == "merge" and p["ref"] == mid]
        for p in hit:
            OI.close(ctx, unit, p["id"], "влит")
        if hit:
            resumed += OI.maybe_resume(ctx, unit, [f"мерж {mid}"])
    return f"продолжено задач {resumed}" if resumed else ""


@events.on("mr.bump")
def resume_on_bump(ctx, ev) -> str:
    """Поднят пин пакета в MR задачи → пререквизит «пакет» закрыт; всё выполнено — продолжение задачи.
    ADAS-52713: пин adas-spec подняли до mr-159, детектор input_status в !182 ждал именно его."""
    from orchestrator.agents.care.tickets import open_items as OI

    key = ev.get("unit") or ""
    if not key or key.startswith("mr:"):
        return ""
    names = {(d.get("name") or "").lower(): d for d in ev["payload"].get("deps") or []}
    done = []
    for p in OI.open_list(ctx.ledger, key):
        d = names.get(p["ref"].lower()) if p["kind"] == "package" else None
        if d:
            note = f"{d['name']} → {d['ver']}" + (f"@{d['chan']}" if d.get("chan") else "")
            OI.close(ctx, key, p["id"], note)
            done.append(f"поднят пин {note}")
    return "продолжение задачи в очереди" if done and OI.maybe_resume(ctx, key, done) else ""


@events.on("mr.pipeline")
def resume_on_build(ctx, ev) -> str:
    """Пайплайн MR задачи прошёл → её пререквизиты «сборка пакета» (build, и manual «ждём мержа и тега» про этот пакет)
    проверяются сразу, не через полчаса open-items; всё выполнено — продолжение задачи (пин на сборку — care/dep_pin).
    26.11 ADAS-55566: rc!1 опубликовал сборку, задача ждала команды."""
    from orchestrator.agents.care.tickets import open_items as OI

    unit = ev.get("unit") or ""
    if not re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", unit):
        return ""
    done = []
    for p in OI.open_list(ctx.ledger, unit):
        if p["kind"] in ("build", "manual") and p.get("blocks"):
            note = OI.check_one(ctx, unit, p)
            if note and OI.close(ctx, unit, p["id"], note):  # закрыл другой — не наше «дождались»
                done.append(note)
    return "продолжение задачи в очереди" if done and OI.maybe_resume(ctx, unit, done) else ""


@events.on("ticket.status")
@events.on("mr.pipeline")
@events.on("mr.merge_status")
@events.on("mr.merged")
def refresh_close(ctx, ev) -> str:
    from orchestrator.agents.care.tickets import close_plan

    unit = ev.get("unit") or ""
    if not unit or unit.startswith("mr:"):
        return ""
    row = next((r for r in ctx.services.jira.search(f"key = {unit}", limit=1)), None)
    if not row or row.get("status_category") == "done":
        return ""
    epic = row.get("type") == "Epic"
    r = close_plan.one(ctx, {**row, "kind": "epic" if epic else "task", **({"mine": True} if epic else {})})
    return f"шагов до закрытия {len(r.get('steps') or [])}"


@events.on("ticket.gone")
def forget_close(ctx, ev) -> str:
    """Задача закрыта или снята с меня — её шаги до закрытия больше не мои (дайджест их не показывает)."""
    unit = ev.get("unit") or ""
    if units.get(ctx.ledger, unit, "close"):
        units.put(ctx.ledger, unit, "close", None, dry=ctx.dry_run)
        units.put(ctx.ledger, unit, "close_model", None, dry=ctx.dry_run)
        return "шаги до закрытия сняты"
    return ""
