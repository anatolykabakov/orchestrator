"""Реакции на закрытые пункты: продолжение задачи (maybe_resume), шаги «демон» — в работу (run_daemon),
напоминания мне и другим (nudge)."""

from __future__ import annotations

import re
import time

from orchestrator.services import units
from orchestrator.agents.care.tickets.open_items.store import (
    DAEMON,
    INBOX,
    ME,
    OTHERS,
    RESUME_KIND,
    TASK_KINDS,
    items,
    locked,
    open_list,
    save,
)


def _step_waited(led, unit: str) -> bool:
    """Сборка пакета, которой ждал шаг задачи (land: build, src=task), закрыта после её последнего прогона."""
    key = re.compile(rf"{re.escape(unit)}[#@]")
    last = max(
        (
            float(w.get("updated") or 0)
            for w in led.work_items(None, limit=500)  # со статусом — по возрастанию id, нужны свежие
            if w.get("status") == "done" and key.match(str(w.get("key", "")))
        ),
        default=0.0,
    )
    return any(
        p["kind"] == "build" and p.get("src") == "task" and (p.get("closed_at") or 0) > last for p in items(led, unit)
    )


def maybe_resume(ctx, unit: str, done: list[str]) -> bool:
    """Закрыты все блокирующие пункты задачи — продолжение задачи в очередь (тот же task_one)."""
    from orchestrator.agents.inbox import queue

    # шаг задачи ждал сборки своих пакетов и дождался — «пин в MR задачи» и «заезд» ставит/ждёт уже продолжение
    # (04.12 ADAS-52487: шаг adcu «ждём сборку tlr/tsr/lmb», пункты пин+заезд из needs держали его навсегда)
    after = _step_waited(ctx.ledger, unit)
    if (
        unit == INBOX
        or unit.startswith("mr:")
        or any(
            p.get("blocks") and not (after and p["kind"] in ("package", "ride")) for p in open_list(ctx.ledger, unit)
        )
    ):
        if done:
            ctx.report(unit, "дождались: " + "; ".join(done)[:300])
        return False
    if any(
        w["kind"] in TASK_KINDS and str(w["key"]).startswith(unit + "@")
        for st in ("queued", "running")
        for w in ctx.ledger.work_items(st, limit=200)
    ):
        # продолжение уже стоит/идёт (событие пайплайна и джоба open-items закрыли пункты одновременно) — второй
        # task.resume шёл бы полным планом (ревью 26.11)
        return False
    from orchestrator.agents.task.plan import landable

    # 04.12 ADAS-52487: отложенный шаг с патчем — посадка механикой в своей джобе (land), а не полный прогон задачи в
    # общей очереди work за часовой чужой задачей
    land = after and landable(ctx.ledger, unit)
    why = (
        "дождались: " + "; ".join(done)[:400] + (" — посади отложенный шаг" if land else " — продолжай отложенные шаги")
    )
    wid = queue.enqueue(
        ctx,
        queue.LAND_KIND if land else RESUME_KIND,
        f"{unit}@{'land' if land else 'open'}:{int(time.time())}",
        {"ticket": unit, "request": why, "source": "auto"},
    )
    units.put(ctx.ledger, unit, "wait", None, dry=ctx.dry_run)
    ctx.report(
        unit, why[:300] + ((" — посадка в очереди" if land else " — продолжение задачи в очереди") if wid else "")
    )
    return bool(wid)


@locked
def run_daemon(ctx, unit: str) -> int:
    """Шаги «демон» с заданием — сам ставит задачу в работу (рамки autonomy.self_steps); попытка — раз в сутки,
    не больше 2: не вышло — пункт переходит ко мне."""
    from orchestrator.core import autonomy
    from orchestrator.agents.inbox import queue

    if unit == INBOX or unit.startswith("mr:") or not autonomy.does(ctx, "self_steps", owner=False):
        return 0
    rows, n, changed = items(ctx.ledger, unit), 0, False
    busy = any(
        w["kind"] in TASK_KINDS and w["key"].startswith(unit)
        for st in ("queued", "running")
        for w in ctx.ledger.work_items(st)
    )
    # работа по задаче только что закончилась — шаги «до закрытия» ещё по старому состоянию (ADAS-51478: шаг
    # «прогнать реплей» остался после сделанного реплея); ждём пересчёта close_plan
    busy = busy or any(
        w["kind"] in TASK_KINDS and w["key"].startswith(unit) and time.time() - float(w.get("updated") or 0) < 6 * 3600
        for w in ctx.ledger.work_items("done", limit=200)
    )
    # 26.11 (ревью сессий ADAS-55322): пункт шага пересоздаётся, когда close_plan переписывает текст (ref — хеш
    # текста) — tries обнулялся, авто-шаг брался каждый день, и после «остановлено владельцем» тоже. Счёт — на задачу.
    since = time.time() - 7 * 86400
    past = ctx.ledger._q(
        "SELECT status, detail, updated FROM work WHERE kind=? AND key LIKE ? AND updated > ?",
        (RESUME_KIND, f"{unit}@step:%", min(since, time.time() - 14 * 86400)),
    )
    stopped = any(
        r["status"] == "cancelled" or str(r["detail"] or "").startswith("остановлено владельцем") for r in past
    )
    tried = sum(1 for r in past if float(r["updated"] or 0) > since)
    due = [p for p in rows if not p.get("closed_at") and p["owner"] == DAEMON and p.get("task")]
    if due and not busy and not stopped and tried < 2 and _replan(ctx, unit):
        rows = items(ctx.ledger, unit)  # план пересчитан — выпавшие шаги закрыты sync_steps
    for p in rows:
        if p.get("closed_at") or p["owner"] != DAEMON or not p.get("task") or busy:
            continue
        if stopped or tried >= 2:
            why = "владелец остановил авто-шаг по задаче" if stopped else "демон уже дважды брал шаги за неделю"
            p.update(owner=ME, what=f"{p['what']} ({why})")
            changed = True
            continue
        if time.time() - p.get("tried_at", 0) < 86400:
            continue
        if p.get("tries", 0) >= 2:
            p.update(owner=ME, what=f"{p['what']} (демон не справился за 2 попытки)")
            changed = True
            continue
        wid = queue.enqueue(
            ctx,
            RESUME_KIND,
            f"{unit}@step:{p['id']}:{p.get('tries', 0)}",
            {"ticket": unit, "request": f"сделай шаг до закрытия: {p['task']}", "source": "auto"},
        )
        if wid:
            p.update(tries=p.get("tries", 0) + 1, tried_at=time.time())
            changed, busy, n, tried = True, True, n + 1, tried + 1
            if autonomy.mode(ctx, "self_steps", owner=False) == "notify":
                ctx.report(unit, f"взял шаг до закрытия: {p['what'][:160]}")
    if changed:
        save(ctx, unit, rows)
    return n


def _replan(ctx, unit: str) -> bool:
    """Перед авто-шагом — «до закрытия» задачи по её состоянию сейчас (close_plan.one): шаги плана живут до утреннего
    пересчёта, а задача за день меняется. 01.12 ADAS-55754: план в 14:45 (MR ещё не было) — «сделай MR»; MR !440
    открыт в 15:xx, в 21:00 open-items взял тот же шаг снова. Пересчёт: у задачи есть MR → шаги по MR, модельный
    шаг выпал и закрыт. → True — пересчитан; False — задачу не прочитать (Jira), шаги как были."""
    jira = ctx.services.jira
    try:
        rows = jira.search(f"key = {unit}", limit=1)
        if not rows:
            return False
        from orchestrator.agents.care.tickets import close_plan

        close_plan.one(ctx, {"kind": "task", **rows[0]})
        return True
    except Exception as e:  # noqa: BLE001 — Jira/GitLab не ответили: шаги прежние, решение как раньше
        ctx.log.info(f"open_items {unit}: «до закрытия» не пересчитан перед авто-шагом ({type(e).__name__})")
        return False


@locked
def nudge(ctx, unit: str) -> None:
    """Висит дольше prereqs.nudge_days — напоминание (другие — один раз, мой ход — и дальше раз в неделю)."""
    days = float(ctx.settings.get("prereqs.nudge_days", 2))
    rows, changed = items(ctx.ledger, unit), False
    for p in rows:
        if p.get("closed_at") or p["owner"] == DAEMON or p["kind"] == "step":
            continue
        age = time.time() - p["since"]
        due = (
            p.get("nudged", 0) == 0
            and age >= days * 86400
            or p["owner"] == ME
            and p.get("nudged")
            and time.time() - p["nudged"] >= 7 * 86400
        )
        if not due:
            continue
        who = "ждём" if p["owner"] == OTHERS else "твой ход"
        ctx.report(
            unit,
            f"⏳ {int(age // 86400)} дн. {who}: {p['what'][:200]}" + (f" (от {p['who']})" if p.get("who") else ""),
            once=f"open:{unit}:{p['id']}:{int(time.time() // (7 * 86400))}",
        )
        p["nudged"], changed = time.time(), True
    if changed:
        save(ctx, unit, rows)
