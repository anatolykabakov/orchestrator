"""Проверка на свежих бегах до наката (ROADMAP AW, S6): накат — дорогой ресурс, катаем только проверенное.

После зелёного гейта ADAS-52330 задача не идёт в накат сразу. Задание bags.gate:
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

from orchestrator.services import units
from orchestrator.agents.inbox import queue

BAG_KIND = "bags.gate"
HARNESS: set[str] = set()  # ноды, для которых офлайн-сравнение уже прогнано автоматически (пока — ни одной)


def replay_flags(mr: str = "") -> list[str]:
    """Ноды, которые replay запускает вживую — флаги node_run_config (клон демона): master или MR replay задачи
    («!N» — ступень 3 прогоняется сразу, до мержа replay)."""
    import json
    import os
    import subprocess

    from orchestrator.services.replay.tool import node_flags

    base = os.path.expanduser("~/atom/.orc/replay")
    ref = "origin/master"
    if mr.strip("!").isdigit():
        n = mr.strip("!")
        subprocess.run(
            ["git", "-C", base, "fetch", "-q", "origin", f"+refs/merge-requests/{n}/head:refs/orc-aw/replay-{n}"],
            capture_output=True,
        )
        ref = f"refs/orc-aw/replay-{n}"
    out = subprocess.run(
        ["git", "-C", base, "show", f"{ref}:config/node_run_config.json"], capture_output=True, text=True
    ).stdout
    try:
        return node_flags(json.loads(out))
    except ValueError:
        return []


def replay_flag(var: str, key: str, flags: list[str]) -> str:
    """Флаг replay для ноды atom_app: ключ конфига или имя переменной без _node (parking_node → parking)."""
    import re

    for c in (key, re.sub(r"_?(aw_)?node_?$", "", var)):
        if c in flags:
            return c
    return ""


def pick(rows: list[dict], cls: str, n: int = 3, min_s: int = 120, settings=None) -> list[dict]:
    """Свежие беги под ноду: распакованы, не короче min_s, годны по каталогу (services/bags/fitness: не реплей с
    ноутбука, сборка не грязная), новые первыми; парковке — с тегом парковки."""
    from orchestrator.services.bags.fitness import catalog_check

    ok = [
        r
        for r in rows
        if r.get("to_unpack_status") == "Done"
        and int(r.get("duration") or 0) >= min_s
        and r.get("bag_name")
        and not catalog_check(r, settings, need_commit=False, min_s=min_s)
    ]
    if cls == "parking":
        tagged = [r for r in ok if ((r.get("ai_tags") or {}).get("overall") or {}).get("parking", 0) >= 50]
        ok = tagged or ok
    return sorted(ok, key=lambda r: r.get("record_date", ""), reverse=True)[:n]


def evaluate(per_bag: list[dict], node: str, flag: str = "") -> dict:
    """Итог по бегам: базовая линия есть, если хоть в одном беге все выходы ноды на месте. Офлайн-сравнение —
    реплей: «запись» (выход легаси из бега) против «live=<флаг>» (нода считает на входах бега)."""
    full = [b for b in per_bag if b["outputs_total"] and b["outputs_present"] == b["outputs_total"]]
    done = node in HARNESS
    if not flag:
        offline = (
            "ноды нет в replay — подключить: флаг в node_run_config и маршруты входов/выходов в topics.json "
            "(MR в adas/replay)"
        )
    elif not full:
        offline = f"в replay есть (live={flag}), но в бегах нет выходов ноды — сравнивать не с чем (рекордер)"
    elif done:
        offline = "ok"
    else:
        offline = f"replay_ab на {full[0]['bag']}: запись против live={flag} — прогнать на стенде с версией из MR"
    return {"bags": per_bag, "baseline": bool(full), "replay": flag, "offline": offline, "ready": done and bool(full)}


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
    from orchestrator.services.aw import migration as aw_migration
    from orchestrator.services.bags.read import env_root
    from orchestrator.services.bags import DEFAULT_API, BagStore, catalog
    from orchestrator.agents.care.ride import ride_bot, ride_checklist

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
        ctx.settings,
    ):
        from orchestrator.services.bags.fitness import motion_check

        why, _m = motion_check(ctx.ledger, env_root(), r["bag_name"], ctx.settings)
        if why:  # 23.11: беги, где машина стояла, — не база для сравнения
            ctx.log.info(f"bag_gate {key}: {r['bag_name']} не годен — {why}")
            continue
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
    p_node = aw_migration.nodes(aw_migration.fetch(ctx, "master").show(aw_migration.MAIN)).get(node, {})
    replay_mr = (units.get(ctx.ledger, key, "aw") or {}).get("replay_mr", "")
    out = evaluate(per_bag, node, replay_flag(node, p_node.get("key", ""), replay_flags(replay_mr)))
    units.put(ctx.ledger, key, "bag_gate", out, dry=ctx.dry_run)
    text = render(key, node, out)
    if out["ready"]:
        mr = (units.get(ctx.ledger, key, "ride") or {}).get("mr") or p.get("mr")
        if mr:
            ride_bot.want(ctx, key, mr, mr.get("title", ""), owner=False)
        ctx.report(key, text + "\n→ в ближайший накат")
    else:  # не вопрос: готовую работу катит ride_bot на пост (care/ride_works) — здесь только что не проверено
        ctx.report(
            key,
            f"{text}\nНа свежих бегах проверено не всё — в отчёт заезда; накат — на пост бота, когда работа готова",
            once=f"bag_gate:{key}:{out['offline']}",
        )
    return out
