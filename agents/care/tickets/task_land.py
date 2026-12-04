"""task_land — посадка отложенного шага задачи: «ждём сборку пакета» дождались → сохранённый патч → перепин на
сборку MR → сборка → push/MR. Своя джоба land (раз в минуту), не общая очередь work.

04.12 ADAS-52487: шаг adcu ждал сборки tlr/tsr/lmb своей же задачи. Сборка tsr вышла в 15:10, событие о ней — в
15:27 (watch раз в 10 мин), продолжение встало в work за часовой ADAS-55783 и шло полным прогоном задачи (план,
бэги, правка моделью заново). Здесь: свои пункты «сборка» задачи проверяются раз в 2 мин, дождались — task.land:
по прошлому плану с патчем, модель — только если сборка красная (ход «почини»). Нельзя по патчу (задача
изменилась) — полное продолжение в work (agents/task: land_only).
"""

from __future__ import annotations

import time

from orchestrator.core import ForEach, Produce, registry
from orchestrator.services import units
from orchestrator.agents.inbox import queue
from orchestrator.agents.care.tickets import open_items as OI

POLL_S = 120  # пункты «сборка» одной задачи — не чаще (GitLab: последний пайплайн MR + его джобы на пункт)


@queue.handler(queue.LAND_KIND)
def land(ctx, payload) -> dict:
    from orchestrator.agents.task import task_one

    return (
        task_one(
            ctx,
            {
                "id": payload["ticket"],
                "request": payload.get("request", ""),
                "source": "auto",
                "land_only": True,
            },
        )
        or {}
    )


def poll_builds(ctx) -> int:
    """Свои пункты «сборка пакета» (шаг задачи ждёт сборку своего MR) — проверить сейчас, а не по событию watch
    (опрос раз в 10 мин) или open-items (раз в 30 мин); все дождались — посадка в очередь. → задач продолжено."""
    resumed = 0
    now = time.time()
    for unit, v in units.scan(ctx.ledger, "open").items():
        rows = [
            p
            for p in (v or {}).get("items") or []
            if p.get("kind") == "build" and p.get("src") == "task" and not p.get("closed_at") and p.get("blocks")
        ]
        key = f"land.poll.{unit}"
        if not rows or now - float(ctx.ledger.get_state(key, "0") or 0) < POLL_S:
            continue
        ctx.ledger.set_state(key, str(now))
        done = []
        for p in rows:
            note = OI.check_one(ctx, unit, p)
            if note and OI.close(ctx, unit, p["id"], note):
                done.append(note)
        if done:
            resumed += bool(OI.maybe_resume(ctx, unit, done))
    return resumed


@registry.agent("land.take")
def take(ctx, _p):
    try:
        net = ctx.ledger.get_json("netcheck.state", {})
    except ValueError:
        net = {}
    if net.get("ok") is False:
        return []
    if ctx.dry_run:
        return [w for w in ctx.ledger.work_items("queued", 50) if w["kind"] == queue.LAND_KIND][:1]
    n = poll_builds(ctx)
    rows = ctx.ledger.work_claim(1, kind=queue.LAND_KIND)
    if n or rows:
        ctx.log.info(f"land: дождались сборок — {n}, посадок взято {len(rows)}")
    return rows


@registry.agent("land.report")
def report(ctx, results):
    results = [r for r in results if r]
    if results:
        ctx.log.info(f"land готово: {len(results)}")
    return {"done": len(results), "details": results}


land_queue = registry.pipeline(
    "land",
    [Produce(lambda ctx: None), take, ForEach(queue.run_one, on_error="collect"), report],
)
