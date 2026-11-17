"""AW-миграция ноды atom_app по ROADMAP (~/atom/aw_migration_roadmap.md, инициатива ADAS-52330): возможности чата.

- aw_task (S0): задача под эпиком ноды на меня — DoD критерия ADAS-52330, паспорт ноды (кодом), чек-лист заезда;
- aw_migrate (S1–S5): задание task по тикету с паспортом и скиллом aw-node-migration; гейт после push — пункт
  open_items `aw_gate` (закрывается, когда паспорт MR задачи проходит критерий кодом).
Дальше по ROADMAP: «закинь ADAS-N в накат» (ride_merge) → бот → заезд (человек) → разбор бэга.
"""

from __future__ import annotations

import re

from ...services import aw_migration, identity, units

DOD = """h3. DoD (критерий ADAS-52330, проверяет оркестратор кодом)
# Класс наследует {{atom::aw::node::Node}}.
# Нода зарегистрирована через {{aw_manager->AddNode(...)}} в {{makeNodes()}}.
# В легаси-цикле не осталось ручных вызовов ноды ({{Start()}}, {{Process()}}, BSW/Fuze-хендлеры).
# Мост-шим, если заводился ради ноды, удалён.
# Нода запускается в replay: флаг в node_run_config и маршруты в topics.json (adas/replay) — сравнение на бегах.
# Поведение на машине не изменилось — чек-лист заезда закрыт (через накатного бота)."""


def _names(arg: str) -> list[str]:
    return [x for x in re.split(r"[,\s]+", arg or "") if x and not re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", x)]


def _epic(ctx, node: dict) -> dict | None:
    jira = ctx.services.jira
    try:
        epics = jira.search('project = ADAS AND labels = "aw-node-migration" AND issuetype = Epic', limit=100)
    except Exception:  # noqa: BLE001
        return None
    m = aw_migration.epic_map([node], epics).get(node["var"])
    return m


def take_task(ctx, msg, arg: str, send) -> dict:
    """«aw_task»: по задаче миграции на ноду — под эпиком ноды, на меня, с паспортом."""
    names = _names(arg)
    src = aw_migration.fetch(ctx, "master")
    if not (names and src):
        send(ctx, msg, "не завёл: назови ноду (rc, blackbox, radar…)" if not names else "adcu master не получил")
        return {"refused": arg}
    main = src.show(aw_migration.MAIN)
    jira, out = ctx.services.jira, []
    for name in names:
        p = aw_migration.passport(src, name, main=main)
        if not p:
            out.append(f"{name}: такой ноды в atom_app нет")
            continue
        g = aw_migration.gate(p)
        if g["ok"]:
            out.append(f"{p['var']}: уже мигрирована по критерию — задача не нужна")
            continue
        epic = _epic(ctx, p) or {}
        title = p["class"].split("::")[-1]
        summary = f"AW-миграция {title}: перевод {p['var']} на Appware" + (
            " (хвосты)" if g["verdict"] == "tails" else ""
        )
        desc = (
            f"Эпик: {epic.get('key', '—')}. ROADMAP AW-миграции (ADAS-52330).\n\n{DOD}\n\n"
            "h3. Паспорт ноды (кодом, adcu master)\n{noformat}\n" + aw_migration.render_passport(p) + "\n{noformat}"
        )
        if ctx.dry_run:
            ctx.log.info(f"[dry] would create AW task «{summary}» under {epic.get('key', '—')}")
            out.append(f"{p['var']}: [dry] «{summary}»")
            continue
        extra = ctx.settings.get("inbox.ticket_fields", {}) or {}
        key = jira.create("ADAS", "Task", summary, desc, extra=extra, epic=epic.get("key", ""))
        try:
            jira.assign(key, identity.login())
        except Exception:  # noqa: BLE001 — назначу руками
            pass
        units.put(ctx.ledger, key, "aw", {"node": p["var"], "epic": epic.get("key", "")}, dry=ctx.dry_run)
        out.append(f"{p['var']}: [{key}]({identity.jira_url()}/browse/{key}) под {epic.get('key', 'без эпика')}")
    send(ctx, msg, "Задачи AW-миграции:\n" + "\n".join(f"- {x}" for x in out))
    return {"post": msg["post_id"], "aw_tasks": out}


def request(p: dict) -> str:
    """Задание кодеру: паспорт, скилл, правила S3, гейт."""
    return (
        f"AW-миграция ноды {p['var']} ({p['class']}) atom_app adcu_soc_sw по ROADMAP ADAS-52330. Открой скилл "
        "aw-node-migration и сделай по нему.\n"
        "1. План: КАЖДЫЙ вызов из паспорта ниже закрыть — заменить подпиской / публикацией или удалить с причиной.\n"
        "2. Код: одна нода — один MR; только перенос, без изменения поведения; файлы ноды, atomApptoCAN_node.{h,cpp}, "
        "конфиги, тесты ноды. Другие ноды не трогать — в накат оркестратор кладёт только правку, где меняется "
        "ровно эта нода.\n"
        "3. Сборка и тесты — verify adcu перед push.\n"
        "После push оркестратор проверит критерий ADAS-52330 кодом (паспорт на MR); красный — доделать.\n\n"
        + aw_migration.render_passport(p)
    )


def take_migrate(ctx, msg, arg: str, tgt: dict, send, queue_task) -> dict:
    """«aw_migrate»: задача миграции в работу — task с паспортом; гейт — пункт open_items aw_gate."""
    from ..care import open_items

    found = re.search(r"[A-Z][A-Z0-9]+-\d+", arg or "")
    key = found.group(0) if found else tgt.get("ticket", "")
    card = units.get(ctx.ledger, key, "aw") if key else {}
    name = (card or {}).get("node") or next(iter(_names(arg)), "")
    if not (key and name):
        send(ctx, msg, "не беру: нужна задача AW-миграции (ADAS-N) и нода — заведи `aw_task` или назови обе")
        return {"refused": arg}
    src = aw_migration.fetch(ctx, "master")
    p = aw_migration.passport(src, name) if src else None
    if not p:
        send(ctx, msg, f"ноды «{name}» в atom_app нет (или adcu не получил)")
        return {"refused": arg}
    units.put(ctx.ledger, key, "aw", {**(card or {}), "node": p["var"]}, dry=ctx.dry_run)
    open_items.add(
        ctx,
        key,
        "aw_gate",
        p["var"],
        f"гейт ADAS-52330: {p['var']} мигрирована (кодом по MR)",
        owner=open_items.DAEMON,
        src="aw_migrate",
    )
    queue_task(ctx, msg, key, request(p))
    send(
        ctx,
        msg,
        f"взял {key}: {p['var']} → AW по паспорту ({len(p['calls'])} вызовов из цикла); гейт проверю кодом после push",
    )
    return {"post": msg["post_id"], "aw_migrate": key, "node": p["var"]}


def take_ride_check(ctx, msg, arg: str, tgt: dict, send) -> dict:
    """«ride_check»: бэг заезда против чек-листа задачи — есть ли топики раздела «записать» (по индексу архива,
    без скачивания); ручные пункты «проверить» — мне открытыми пунктами."""
    from ...services.bagread import env_root
    from ...services.bags import BagStore
    from ..care import open_items, ride_checklist

    found = re.search(r"[A-Z][A-Z0-9]+-\d+", arg or "")
    key = found.group(0) if found else tgt.get("ticket", "")
    bag = next(
        (
            x
            for x in re.split(r"[,\s]+", arg or "")
            if x.startswith(("BAG_", "bag_")) or re.match(r"\d{4}_\d{2}_\d{2}", x)
        ),
        "",
    )
    cl = units.get(ctx.ledger, key, "ride_checklist") if key else {}
    if not (key and bag and cl):
        send(ctx, msg, "не разобрал: нужны задача AW-миграции с чек-листом (ADAS-N) и бэг (BAG_…)")
        return {"refused": arg}
    res = ride_checklist.check_bag(BagStore(env_root()).topics(bag), cl)
    units.put(ctx.ledger, key, "ride_result", {**res, "bag": bag}, dry=ctx.dry_run)
    if res["ok"]:
        for c in cl["check"]:
            if not c["auto"]:
                open_items.add(
                    ctx,
                    key,
                    "manual",
                    f"{bag}:{c['id']}",
                    f"заезд {bag}: {c['what']}",
                    owner=open_items.ME,
                    src="ride_check",
                )
    send(ctx, msg, ride_checklist.render_bag(bag, res, cl))
    return {"post": msg["post_id"], "ride_check": key, "ok": res["ok"]}
