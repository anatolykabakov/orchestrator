"""Проверка на свежих бегах до наката (ROADMAP AW, S6): накат — дорогой ресурс, катаем только проверенное.

После зелёного гейта ADAS-52330 задача не идёт в накатку сразу. Задание bags.gate:
1. свежие беги из бег-навигатора (каталог за `bag_gate.days`, распакованы, длиннее `bag_gate.min_s`; для
   парковочных нод — с тегом парковки);
2. в каждом — есть ли выходы ноды из чек-листа (по индексу архива, без скачивания): базовая линия легаси-ноды,
   с которой сравнивать AW-версию;
3. офлайн-эквивалентность (AW-нода на входах бега против записанного выхода легаси) — для нод atom_app харнесса
   пока нет (ROADMAP: строится на пилоте RC); пакеты (lmb, localization, navigation) — реплеем.
Итог — в карточку (`bag_gate`). Офлайн-проверка прошла → «катать» (рамка ride_auto); не прошла или нечем
проверить → мне: что есть на свежих бегах и что не проверено, решение катать — моё.
"""

from __future__ import annotations

import datetime as dt

from ...services import units
from ..inbox import queue

BAG_KIND = "bags.gate"
HARNESS: set[str] = set()  # ноды atom_app с офлайн-харнессом (бег → нода legacy / AW → сравнение выходов)


def pick(rows: list[dict], cls: str, n: int = 3, min_s: int = 120) -> list[dict]:
    """Свежие беги под ноду: распакованы, не короче min_s, новые первыми; парковке — с тегом парковки."""
    ok = [
        r
        for r in rows
        if r.get("to_unpack_status") == "Done" and int(r.get("duration") or 0) >= min_s and r.get("bag_name")
    ]
    if cls == "parking":
        tagged = [r for r in ok if ((r.get("ai_tags") or {}).get("overall") or {}).get("parking", 0) >= 50]
        ok = tagged or ok
    return sorted(ok, key=lambda r: r.get("record_date", ""), reverse=True)[:n]


def evaluate(per_bag: list[dict], node: str) -> dict:
    """Итог по бегам: базовая линия есть, если хоть в одном беге все выходы ноды на месте."""
    full = [b for b in per_bag if b["outputs_total"] and b["outputs_present"] == b["outputs_total"]]
    offline = node in HARNESS
    return {
        "bags": per_bag,
        "baseline": bool(full),
        "offline": (
            "ok" if offline and full else ("нет харнесса для ноды atom_app" if not offline else "нет базовой линии")
        ),
        "ready": offline and bool(full),
    }


def render(key: str, node: str, res: dict) -> str:
    lines = [f"Свежие беги для {node} ({key}):"]
    for b in res["bags"]:
        lines.append(
            f"- {b['bag']} ({b['vehicle']}, {b['date']}): выходы ноды {b['outputs_present']}/{b['outputs_total']}"
        )
    if not res["bags"]:
        lines.append("- подходящих свежих бегов нет")
    lines.append(
        "Базовая линия легаси-ноды: " + ("есть" if res["baseline"] else "нет (выходов ноды нет в бегах — рекордер)")
    )
    lines.append(f"Офлайн-проверка: {res['offline']}")
    return "\n".join(lines)


def queue_gate(ctx, key: str, node: str, mr: dict | None = None) -> int | None:
    """Проверка на свежих бегах в очередь (индекс архива бега — минуты, поэтому фоном)."""
    return queue.enqueue(ctx, BAG_KIND, f"{key}:{node}", {"key": key, "node": node, "mr": mr or {}})


@queue.handler(BAG_KIND)
def run(ctx, p: dict) -> dict:
    from ...services import aw_migration
    from ...services.bagread import env_root
    from ...services.bags import DEFAULT_API, BagStore, catalog
    from . import ride_bot, ride_checklist

    key, node = p["key"], p["node"]
    cl = units.get(ctx.ledger, key, "ride_checklist") or {}
    if not cl:
        src = aw_migration.fetch(ctx, "master")
        pas = aw_migration.passport(src, node) if src else None
        cl = ride_checklist.make(ctx, key, pas) if pas else {}
    days = int(ctx.settings.get("bag_gate.days", 7))
    today = dt.date.today()
    rows = catalog(DEFAULT_API, today - dt.timedelta(days=days), today, limit=300)
    store = BagStore(env_root())
    per_bag = []
    for r in pick(
        rows,
        cl.get("class", "can"),
        int(ctx.settings.get("bag_gate.bags", 3)),
        int(ctx.settings.get("bag_gate.min_s", 120)),
    ):
        try:
            res = ride_checklist.check_bag(store.topics(r["bag_name"]), cl)
        except Exception as e:  # noqa: BLE001 — бег без индекса: пропускаем
            ctx.log.info(f"bag_gate {key}: {r['bag_name']} — индекс не прочитан ({type(e).__name__})")
            continue
        per_bag.append(
            {
                "bag": r["bag_name"],
                "vehicle": r.get("vehicle", ""),
                "date": str(r.get("record_date", ""))[:10],
                "outputs_present": len(res["present"]),
                "outputs_total": len(res["present"]) + len(res["missing"]),
            }
        )
    out = evaluate(per_bag, node)
    units.put(ctx.ledger, key, "bag_gate", out, dry=ctx.dry_run)
    text = render(key, node, out)
    if out["ready"]:
        mr = (units.get(ctx.ledger, key, "ride") or {}).get("mr") or p.get("mr")
        if mr:
            ride_bot.want(ctx, key, mr, mr.get("title", ""), owner=False)
        ctx.report(key, text + "\n→ в ближайшую накатку")
    else:
        ctx.report(
            key,
            f"❗ к тебе: {text}\nНа свежих бегах не проверено до конца — накат дорогой: катать? «@qwen закинь {key} в накатку»",
            once=f"bag_gate:{key}:{out['offline']}",
        )
    return out
