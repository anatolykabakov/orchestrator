"""Что ревьюить: очередь (полный обход / wake), состояние ревью по MR в ledger, бюджет ходов модели за прогон."""

from __future__ import annotations

import json

from orchestrator.core.errors import SkipItem


def select_queue(ctx, _params):
    gl = ctx.services.gitlab
    projects = ctx.settings.get("review.projects", [])
    queue = gl.review_queue  # прод: MR где я ревьюер; fake: все
    from orchestrator.agents.inbox import hold
    from orchestrator.agents.inbox.gitlab.queue import by_id
    from orchestrator.agents.care.events import wake

    if gl.targets:
        found = queue(projects or None)
    else:
        # полный обход очереди раз в 3 ч; между ними — MR с новым head / репликой (watch: mr.review)
        g = wake.gate(ctx, "mr-review")
        if g is None:
            return []
        full, keys = g
        found = queue(projects or None) if full else by_id(ctx, gl, keys)
    mrs = [m for m in found if not (m.get("mine") and hold.active(ctx, m))]  # мой MR на паузе
    ctx.log.info(f"очередь ревью: {len(mrs)} MR")
    return mrs


def state(ctx, mr) -> dict:
    """Состояние ревью MR: head, который смотрели, отпечаток диффа автора (fp), сколько комментариев написано."""
    raw = ctx.ledger.get_state(f"review.state.{mr['id']}", "") if hasattr(ctx.ledger, "get_state") else ""
    return json.loads(raw) if raw else {}


def remember(ctx, mr, **kw):
    if ctx.dry_run:
        return
    st = {**state(ctx, mr), **kw}
    ctx.ledger.set_state(f"review.state.{mr['id']}", json.dumps(st))


def wake_again(ctx, mr) -> None:
    """Ревью MR не состоялось/отложено — следующим прогоном (не ждать полного обхода очереди). Не больше 3 раз на
    head: 25.11 adcu!2970 после мержа (ветки нет) — 16 прогонов подряд с «couldn't find remote ref» (ревью 26.11)."""
    from orchestrator.agents.care.events import wake

    key = f"review.again.{mr.get('id', '')}@{str(mr.get('sha', ''))[:12]}"
    n = int(ctx.ledger.get_state(key, "0") or 0)
    if n >= 3:
        ctx.log.info(f"mr-review {mr.get('id', '')}: отложено уже {n} раз на этом head — жду новый head или обход")
        return
    if not ctx.dry_run:
        ctx.ledger.set_state(key, str(n + 1))
    wake.poke(ctx, "mr-review", mr.get("id", ""))


_BUDGET: dict[str, list[int]] = {}  # run_id → [ревью ходом модели в этом прогоне]


def _used(ctx) -> list[int]:
    run = f"{ctx.run_id}:{id(ctx.ledger)}"
    if run not in _BUDGET:
        _BUDGET.clear()  # прошлые прогоны не копим
    return _BUDGET.setdefault(run, [0])


def take_turn(ctx, mr) -> None:
    """Место в бюджете ревью ходом модели за прогон (review.max_mrs_per_run); нет места — MR в wake, SkipItem.
    Лимит — на ревью ходом модели, а не на MR очереди (аудит ponytail 15.11: Limit до ForEach съедал места MR
    «без изменений», и последние 6 из 16 не смотрелись никогда)."""
    used, cap = _used(ctx), ctx.settings.get("review.max_mrs_per_run", 3)
    if used[0] >= cap:
        wake_again(ctx, mr)
        raise SkipItem(f"{mr['id']}: лимит ревью за прогон ({cap}) — в следующий прогон")
    used[0] += 1


def give_back_turn(ctx) -> None:
    """До хода модели не дошло — место в бюджете возвращается (ревью 26.11: три перебазированных MR съедали лимит,
    MR с изменениями ждали следующего прогона)."""
    _used(ctx)[0] -= 1
