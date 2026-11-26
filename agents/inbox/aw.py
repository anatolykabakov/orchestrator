"""AW-миграция ноды atom_app по ROADMAP (~/atom/aw_migration_roadmap.md, инициатива ADAS-52330): возможности чата.

- aw_task (S0): задача под эпиком ноды на меня — DoD критерия ADAS-52330, паспорт ноды (кодом), чек-лист заезда;
- aw_migrate (S1–S5): задание task по тикету с паспортом и скиллом aw-node-migration; гейт после push — пункт
  open_items `aw_gate` (закрывается, когда паспорт MR задачи проходит критерий кодом).
Дальше по ROADMAP: «закинь ADAS-N в накат» (ride_merge) → бот → заезд (человек) → разбор бэга.
"""

from __future__ import annotations

import re

from orchestrator.services import identity, units
from orchestrator.services.aw import migration as aw_migration
from orchestrator.agents import prompts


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
    dod = prompts.text("aw.dod")  # DoD формулы миграции — Jira wiki, без подстановок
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
            f"Эпик: {epic.get('key', '—')}. ROADMAP AW-миграции (ADAS-52330).\n\n{dod}\n\n"
            "h3. Паспорт ноды (кодом, adcu master)\n{noformat}\n" + aw_migration.render_passport(p) + "\n{noformat}"
        )
        if ctx.dry_run:
            ctx.log.info(f"[dry] would create AW task «{summary}» under {epic.get('key', '—')}")
            out.append(f"{p['var']}: [dry] «{summary}»")
            continue
        extra = ctx.settings.get("inbox.ticket_fields", {}) or {}
        try:
            key = jira.create("ADAS", "Task", summary, desc, extra=extra, epic=epic.get("key", ""))
        except Exception as e:  # noqa: BLE001 — 27.11 (ревью): одна нода не роняет остальные и не повторяет весь ход
            out.append(f"{p['var']}: не завёл — {type(e).__name__}: {str(e)[:120]}")
            continue
        # заведено — пост обработан: повтор хода (сбой дальше) не заводит тот же тикет второй раз
        from orchestrator.agents.inbox import core

        core.mark(ctx, "chat", msg["post_id"])
        try:
            jira.assign(key, identity.login())
        except Exception:  # noqa: BLE001 — назначу руками
            pass
        units.put(
            ctx.ledger,
            key,
            "aw",
            {"node": p["var"], "epic": epic.get("key", ""), "package": default_package(p)},
            dry=ctx.dry_run,
        )
        out.append(f"{p['var']}: [{key}]({identity.jira_url()}/browse/{key}) под {epic.get('key', 'без эпика')}")
    send(ctx, msg, "Задачи AW-миграции:\n" + "\n".join(f"- {x}" for x in out))
    made = [k for x in out for k in re.findall(r"\[([A-Z][A-Z0-9]+-\d+)\]", x)]
    # ticket — для цепочки в одном блоке («заведи и сделай»: aw_task, затем aw_migrate new / без ключа)
    return {"post": msg["post_id"], "aw_tasks": out, **({"ticket": made[0]} if made else {})}


def request_contract(p: dict) -> str:
    """Ступень 1: только контракт-тест полного цикла, легаси-параметр (config/prompts/aw.md, contract)."""
    return prompts.render("aw.contract", var=p["var"], cls=p["class"], passport=aw_migration.render_passport(p))


def default_package(p: dict) -> str:
    """Каталог пакета ноды внутри adcu по умолчанию: app/atom/<ключ конфига или имя без _node>."""
    return "app/atom/" + (p.get("key") or re.sub(r"_?(aw_)?node_?$", "", p["var"]))


def _is_epic(ctx, key: str) -> bool:
    try:
        rows = ctx.services.jira.search(f"key = {key}", limit=1)
    except Exception:  # noqa: BLE001 — не узнали тип — считаем задачей
        return False
    return bool(rows) and str(rows[0].get("type", "")).lower() in ("epic", "эпик")


def _task_of(ctx, name: str) -> str:
    """Открытая задача AW-миграции ноды из карточек (aw.node), не эпик и не закрытая (тикет — в Jira)."""
    for key, card in units.scan(ctx.ledger, "aw").items():
        if not isinstance(card, dict) or not card.get("node"):
            continue
        n = card["node"].lower()
        q = name.lower()
        if (n == q or re.sub(r"_?(aw_)?node_?$", "", n) == q) and not _is_epic(ctx, key):
            rows = ctx.services.jira.search(f"key = {key}", limit=1) if hasattr(ctx.services.jira, "search") else []
            if rows and rows[0].get("status_category") != "done":
                return key
    return ""


def take_migrate(ctx, msg, arg: str, tgt: dict, send, queue_task, new: str = "") -> dict:
    """«aw_migrate»: задача миграции в работу — ступень 1 формулы (контракт-тест); гейты — пункты open_items.
    Дали эпик «AW-миграция: X» — в работу берётся не он, а задача под ним (aw_task): эпик — контейнер (ADAS-52330)."""
    from orchestrator.agents.care.tickets import open_items

    found = re.search(r"[A-Z][A-Z0-9]+-\d+", arg or "")
    key = found.group(0) if found else ""
    if not key and (arg or "").split()[:1] == ["new"]:
        key = new
    name0 = next(iter(_names(arg.replace("new", ""))), "")
    if not key and name0:  # «сделай AW-миграцию RC» без ключа: открытая задача ноды или новая под эпиком
        key = _task_of(ctx, name0)
        if not key:
            made = take_task(ctx, msg, name0, send)
            key = made.get("ticket", "")
        arg = f"{key} {name0}" if key else arg
    key = key or tgt.get("ticket", "")
    if key and _is_epic(ctx, key):
        name = next(iter(_names(arg)), "") or (units.get(ctx.ledger, key, "aw") or {}).get("node", "")
        made = take_task(ctx, msg, name, send) if name else {}
        new = [k for x in made.get("aw_tasks", []) for k in re.findall(r"\[([A-Z][A-Z0-9]+-\d+)\]", x)]
        if not new:
            send(ctx, msg, f"{key} — эпик: работаю по задаче под ним, а её завести не вышло — назови ноду")
            return {"refused": arg}
        for item in open_items.open_list(ctx.ledger, key):  # прежние пункты эпика — теперь у задачи
            if item["kind"] in ("aw_formula", "aw_contract", "aw_gate"):
                open_items.close(ctx, key, item["id"], f"работа — в задаче {new[0]}")
        key, arg = new[0], f"{new[0]} {name}"
    card = units.get(ctx.ledger, key, "aw") if key else {}
    name = (card or {}).get("node") or next(iter(_names(arg)), "")
    if not (key and name):
        send(ctx, msg, "не беру: нужна задача AW-миграции (ADAS-N) и нода — заведи `aw_task` или назови обе")
        return {"refused": arg}
    from orchestrator.agents.inbox import act

    if act.task_busy(ctx, key):  # 27.11 (ревью): по тикету уже идёт task.run — второй не ставим
        send(ctx, msg, f"{key} уже в работе — итог напишу в её тред")
        return {"post": msg["post_id"], "aw_migrate": key, "busy": True}
    src = aw_migration.fetch(ctx, "master")
    p = aw_migration.passport(src, name) if src else None
    if not p:
        send(ctx, msg, f"ноды «{name}» в atom_app нет (или adcu не получил)")
        return {"refused": arg}
    units.put(
        ctx.ledger,
        key,
        "aw",
        {"package": default_package(p), **(card or {}), "node": p["var"], "stage": "contract"},
        dry=ctx.dry_run,
    )
    card = units.get(ctx.ledger, key, "aw") or {}
    units.put(  # легаси-файлы ноды на master — для оракула и проверки, что контракт описывает именно их
        ctx.ledger,
        key,
        "aw",
        {**card, "legacy_files": p.get("files") or [], "legacy_sha": src._git("rev-parse", src.ref).strip()},
        dry=ctx.dry_run,
    )
    open_items.add(
        ctx,
        key,
        "aw_formula",
        p["var"],
        f"формула миграции {p['var']}: контракт → реализация → app/atom пакетом (гейт кодом по MR)",
        owner=open_items.DAEMON,
        src="aw_migrate",
    )
    if not queue_task(ctx, msg, key, request_contract(p)):  # dry / уже в очереди — «взял» не говорим
        send(ctx, msg, f"{key}: задание не поставлено (dry или уже в очереди)")
        return {"post": msg["post_id"], "aw_migrate": key, "queued": None}
    send(
        ctx,
        msg,
        f"взял {key}: {p['var']} → AW по формуле — сначала контракт-тест полного цикла (legacy), потом реализация "
        f"до зелёного aw-параметра; {len(p['calls'])} вызовов из цикла по паспорту, гейты — кодом",
    )
    return {"post": msg["post_id"], "aw_migrate": key, "node": p["var"]}


def take_ride_check(ctx, msg, arg: str, tgt: dict, send) -> dict:
    """«ride_check»: бэг заезда против чек-листа задачи — есть ли топики раздела «записать» (по индексу архива,
    без скачивания); ручные пункты «проверить» — мне открытыми пунктами."""
    from orchestrator.services.bags.read import env_root
    from orchestrator.services.bags import BagStore
    from orchestrator.agents.care.tickets import open_items

    from orchestrator.agents.care.ride import ride_checklist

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


_AW_ASK = re.compile(r"(?i)\bAW\b|appware|миграц")


def facts_block(ctx, query: str) -> str:
    """Просьба про AW-миграцию ноды → свежие факты кодом в промпт чата (не память сессии: 18.11 модель сказала
    «миграция сделана, !2917 Ready» про закрытый MR): гейт ноды на master, AW-задачи и эпик, их MR с состоянием."""
    if not _AW_ASK.search(query or ""):
        return ""
    try:
        src = aw_migration.fetch(ctx, "master")
        if not src:
            return ""
        all_nodes = aw_migration.nodes(src.show(aw_migration.MAIN))
        hits = [
            n for w in re.findall(r"[A-Za-z][A-Za-z0-9_]{1,30}", query) for n in [aw_migration.find(all_nodes, w)] if n
        ]
        if not hits:
            return ""
        n = hits[0]
        g = aw_migration.gate({**n, "inherits_aw": n["registered"]})
        lines = [
            f"# AW-МИГРАЦИЯ {n['var']} — факты кодом на сейчас (верь им, а не памяти сессии)",
            f"master adcu {src.sha()}: гейт ADAS-52330 — {g['verdict']} (ручных вызовов из легаси-цикла {g['calls']})",
        ]
        gl = ctx.services.gitlab
        for key, card in units.scan(ctx.ledger, "aw").items():
            if isinstance(card, dict) and card.get("node") == n["var"]:
                mrs = (
                    gl.mrs_for_ticket(key, repo=aw_migration.PROJECT, state="all")
                    if hasattr(gl, "mrs_for_ticket")
                    else []
                )
                mr = "; ".join(f"{m['id'].rsplit('/', 1)[-1]} {m.get('state', '?')}" for m in mrs) or "MR нет"
                lines.append(
                    f"задача {key}{' (эпик)' if _is_epic(ctx, key) else ''}: ступень {card.get('stage', '—')}; {mr}"
                )
        lines.append(
            "Нода не мигрирована на master и открытого MR задачи нет — делать по формуле: aw_migrate "
            "(на эпик оркестратор сам заведёт задачу под ним)."
            if g["verdict"] != "migrated"
            else "Нода уже мигрирована на master."
        )
        return prompts.block("\n".join(lines))
    except Exception as e:  # noqa: BLE001 — без фактов ответ всё равно возможен
        ctx.log.info(f"chat: AW-факты не собраны ({type(e).__name__}: {str(e)[:120]})")
        return ""
