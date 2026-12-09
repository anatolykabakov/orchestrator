"""События по моей работе — вход демона вместо «каждая джоба опрашивает сама» (docs/assistant_plan.md, «Структура», шаг 3).

Опросчики (agents/events/watch и др.) кладут нормализованные события: источник, единица работы (ADAS-N / mr:<id>), вид, ключ
дедупа, данные — emit(). Каждое событие сразу пишется в журнал карточки работы (core/services/units) — «трекать всё»
получается само, без доработки каждой джобы. Обработчики подписываются на вид: @on("mr.head"); диспетчер (джоба
events, раз в минуту) раздаёт необработанные события. Новый сценарий — обработчик на вид события, а не новая джоба
со своим опросом, дедупом и состоянием.

Виды: mr.new / mr.head / mr.pipeline / mr.merge_status / mr.merged / mr.closed; ticket.new / ticket.status /
ticket.gone. Ключ дедупа — вид + единица + новое значение (то же изменение второй раз не встаёт).
"""

from __future__ import annotations

import json
from collections.abc import Callable

_HANDLERS: dict[str, list[Callable]] = {}


def on(kind: str):
    """Обработчик вида события (kind или «*» — на все). handler(ctx, event: dict) → строка-итог или ''."""

    def deco(fn):
        _HANDLERS.setdefault(kind, []).append(fn)
        return fn

    return deco


def handlers(kind: str) -> list[Callable]:
    return _HANDLERS.get(kind, []) + _HANDLERS.get("*", [])


def emit(
    ctx, source: str, unit: str, kind: str, key: str, payload: dict | None = None, text: str = "", link: str = ""
) -> int | None:
    """Событие → ledger (дедуп по key) и строка в журнал карточки. dry — только лог."""
    if ctx.dry_run:
        ctx.log.info(f"[dry] event {kind} {unit}: {text or key}")
        return None
    eid = ctx.ledger.event_add(source, unit, kind, key, json.dumps(payload or {}, ensure_ascii=False))
    if eid and text:
        from orchestrator.core.services import units

        units.event(ctx.ledger, unit, source, text, link)
    return eid


NET_RETRIES = 30  # событие со сбоем сети у обработчика — повтор каждый тик (~минута), не дольше получаса


def _net(e: Exception) -> bool:
    import urllib.error

    return isinstance(e, (urllib.error.URLError, ConnectionError, TimeoutError))


def dispatch(ctx, limit: int = 50) -> list[dict]:
    """Необработанные события → обработчики. Сбой обработчика — в detail, событие помечается (не крутим вечно).
    27.11 (ревью): сбой сети (NetBird ~09–13) — событие не помечается, повтор следующим тиком (до NET_RETRIES):
    иначе проверка отката пина по head и продолжение задачи терялись. Обработчики идемпотентны (свои done-ключи)."""
    out = []
    for ev in ctx.ledger.events_pending(limit):
        try:
            ev["payload"] = json.loads(ev.get("payload") or "{}")
        except ValueError:
            ev["payload"] = {}
        notes, net = [], False
        for fn in handlers(ev["kind"]):
            try:
                r = fn(ctx, ev)
                if r:
                    notes.append(f"{fn.__module__.rsplit('.', 1)[-1]}.{fn.__name__}: {r}")
            except Exception as e:  # noqa: BLE001 — один обработчик не валит остальные
                net = net or _net(e)
                notes.append(f"{fn.__name__}: {type(e).__name__}: {e}"[:200])
                ctx.log.warn(f"events: {ev['kind']} {ev['unit']} — {fn.__name__} упал: {type(e).__name__}: {e}"[:300])
        if net and not ctx.dry_run:
            k = f"events.net_retry.{ev['id']}"
            n = int(ctx.ledger.get_state(k, "0") or 0) + 1
            if n < NET_RETRIES:
                ctx.ledger.set_state(k, str(n))
                out.append({"id": ev["id"], "kind": ev["kind"], "unit": ev["unit"], "notes": notes, "retry": n})
                continue
        if not ctx.dry_run:
            ctx.ledger.event_done(ev["id"], "; ".join(notes))
            ctx.ledger.del_state(f"events.net_retry.{ev['id']}")
        out.append({"id": ev["id"], "kind": ev["kind"], "unit": ev["unit"], "notes": notes})
    return out
