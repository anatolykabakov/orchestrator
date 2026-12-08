"""task_wait — продолжение отложенной задачи: needs плана → пререквизиты (care/open_items), задание task.resume.

План задачи пишет в needs, чего ждёт (MR, релиз пакета, заезд, ответ). remember() превращает это в пререквизиты
единицы работы; проверяет их джоба open-items (раз в 30 мин) и события (mr.merged, mr.bump — care/watch); когда всё
выполнено — задание task.resume в очередь work (тот же task_one, запрос «дождались …, продолжай»).
"""

from __future__ import annotations

import time

from orchestrator.services import units
from orchestrator.agents.inbox import queue

from orchestrator.agents.care.tickets.open_items.store import MR_REF, RESUME_KIND  # noqa: E402 — одни константы с open_items


def refs(text: str) -> list[str]:
    """«ждём мержа adas/adas-spec!159 и navigation!12» → полные ссылки group/proj!N (короткие без группы — мимо)."""
    return list(dict.fromkeys(f"{p}!{n}" for p, n in MR_REF.findall(text or "")))


def remember(ctx, key: str, needs: str) -> list[str]:
    """Конец задачи: needs плана → текст «ждём» (карточка) и пререквизиты (care/open_items: мерж, выпуск, пакет, заезд,
    ответ…) — их проверяет джоба open-items и продолжает задачу, когда всё выполнено. needs нет — ожидание снимается."""
    from orchestrator.agents.care.tickets import open_items

    if ctx.dry_run:
        return []
    if not (needs or "").strip() or open_items.store.NOTHING.match(" ".join(needs.split())):
        units.put(ctx.ledger, key, "wait", None)  # «ничего блокирующего нет» — ждать нечего
        return []
    prev = units.get(ctx.ledger, key, "wait") or {}
    units.put(ctx.ledger, key, "wait", {"mrs": refs(needs), "needs": needs[:500], "since": time.time()})
    # те же needs, что в прошлом прогоне — уже дождавшиеся пункты не заводим снова (петля resume); новые needs — ждём
    open_items.from_needs(ctx, key, needs, source="plan", skip_waited=prev.get("needs") == needs[:500])
    return refs(needs)


@queue.handler(RESUME_KIND)
def resume(ctx, payload) -> dict:
    from orchestrator.agents.task import task_one

    return (
        task_one(
            ctx, {"id": payload["ticket"], "request": payload.get("request", ""), "source": payload.get("source", "")}
        )
        or {}
    )
