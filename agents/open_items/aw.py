"""Проверки пунктов заезда (aw, ride_check, legacy_rm): готов ли заезд, очистка, перевод стадий в работу."""

from __future__ import annotations

import re
import time

from orchestrator.core.services import units
from orchestrator.agents.open_items.store import DAEMON, ME, RESUME_KIND, TASK_KINDS, add

INFRA_HOLD_S = 2 * 3600  # после сбоя инфраструктуры — пауза до повтора (чинит человек; попытка не засчитана)


def _aw_busy(ctx, unit: str) -> bool:
    """Над задачей уже работают: задание по ней в очереди или идёт (task.run / task.resume)."""
    return any(
        w["kind"] in TASK_KINDS and (w["key"].startswith(unit + "#") or w["key"].startswith(unit + "@"))
        for st in ("queued", "running")
        for w in ctx.ledger.work_items(st)
    )


def aw_check(ctx, unit: str, item: dict, kind: str, node: str) -> str:
    """Гейт формулы (core/services/aw/migration.formula_gate) по фактам MR задачи: первый красный пункт → его рецепт
    (config/prompts/aw.md) в сессию задачи, тем же MR, если над задачей никто не работает; ≤ 2 попытки на рецепт,
    потом — мне. Всё зелёное → чек-лист заезда, свежие беги (bag_gate) и пункт «заезд». Задача на любой ступени
    (в т.ч. начатая до текущей схемы) догоняет схему сама — MR не закрывается и не пересоздаётся."""
    from orchestrator.core.services.aw import migration as aw_migration
    from orchestrator.agents.shared import prompts
    from orchestrator.agents.chat import aw
    from orchestrator.agents.ride import bag_gate, ride_checklist

    gl = ctx.services.gitlab
    mrs = [m for m in gl.mrs_for_ticket(unit, repo=aw_migration.PROJECT) if m.get("mine") is True]
    if not mrs:
        return ""  # MR ещё нет — идёт ступень 1 (задание поставил aw_migrate)
    src = aw_migration.fetch(ctx, "!" + mrs[0]["id"].rsplit("!", 1)[-1])
    pas = aw_migration.passport(src, node) if src else None
    if pas is None:
        return ""
    card = units.get(ctx.ledger, unit, "aw") or {}
    items = aw_migration.formula_gate(src, pas, card)
    c_item = items[0]
    bus_ok = next((i["ok"] for i in items if i["id"] == "contract_bus"), True)
    if c_item["ok"] and bus_ok and not card.get("contract_sha"):  # контракт впервые зелёный — фиксируем его sha
        card = {
            **card,
            "contract_sha": src._git("rev-parse", src.ref).strip(),
            "contract_test": c_item["detail"].split(", ")[0],
        }
    red = aw_migration.first_red(items)
    card = {**card, "gate": "green" if red is None else red["id"]}
    units.put(ctx.ledger, unit, "aw", card, dry=ctx.dry_run)
    if red is not None:
        if _aw_busy(ctx, unit):
            return ""
        tries = dict(card.get("tries") or {})
        n = tries.get(red["id"], 0)
        bad = units.get(ctx.ledger, unit, "infra") or {}
        if n and bad.get("at", 0) > card.get("queued_at", 0):  # прошлая попытка упала на инфраструктуре
            if time.time() - bad["at"] < INFRA_HOLD_S:
                return ""  # мне уже написано (task.infra); ждём починки, попытку не тратим
            n -= 1  # не засчитываем и пробуем снова
            tries[red["id"]] = n
            card = {**card, "queued_at": time.time()}
        if n >= 2:
            ctx.report(
                unit,
                f"❗ к тебе: {unit} — пункт формулы «{red['id']}» не выходит за 2 попытки: {red['detail'][:200]}",
                once=f"aw:{unit}:{red['id']}",
            )
            return ""
        req = prompts.render(
            f"aw.{red['recipe']}",
            var=pas["var"],
            cls=pas["class"],
            base=re.sub(r"_?(aw_)?node_?$", "", pas["var"]),
            passport=aw_migration.render_passport(pas),
            test=card.get("contract_test", "") or c_item["detail"],
            package=card.get("package", "") or aw.default_package(pas),
            hint=(
                f"Подсказка: готовая реализация переезда — {card['predecessor']}; бери её как основу. "
                if card.get("predecessor")
                else ""
            ),
            legacy=", ".join(card.get("legacy_files") or []) or "(файлы ноды на master — см. паспорт)",
            legacy_sha=card.get("legacy_sha", "") or "точка ответвления от master",
            contract_sha=card.get("contract_sha", ""),
            detail=red["detail"],
        )
        runs = int(card.get("runs", 0)) + 1  # ключ задания уникален на запуск: очередь не повторяет (kind, key)
        _queue_stage(ctx, unit, f"aw.{red['id']}:{n}.{runs}", req)
        nxt = {**card, "tries": {**tries, red["id"]: n + 1}, "queued_at": time.time(), "runs": runs}
        if red["id"] == "contract_bus":  # контракт переписывается через адаптер — новый базис для drift
            nxt.pop("contract_sha", None)
        units.put(ctx.ledger, unit, "aw", nxt, dry=ctx.dry_run)
        units.event(ctx.ledger, unit, "формула", f"пункт «{red['id']}» → рецепт {red['recipe']}", "", dry=ctx.dry_run)
        return ""
    ride = units.get(ctx.ledger, unit, "ride") or {}
    if not ride.get("gate_green"):
        ride_checklist.make(ctx, unit, pas)  # чек-лист уйдёт с коммитом в тред бота
        # накат — дорогой ресурс: сначала свежие беги (bag_gate), «катать» — только если там проверено
        ride = {**ride, "mr": mrs[0], "desc": mrs[0].get("title", ""), "gate_green": time.time()}
        units.put(ctx.ledger, unit, "ride", ride, dry=ctx.dry_run)
        bag_gate.queue_gate(ctx, unit, node, mrs[0])
        add(ctx, unit, "ride_check", node, f"заезд {node} по чек-листу: записать и проверить", owner=ME, src="aw")
    return f"формула зелёная на {mrs[0]['id'].rsplit('/', 1)[-1]} — дальше свежие беги и накат"


def clean_ride(ctx, unit: str, node: str, res: dict) -> None:
    """Чистый заезд AW-ноды: счётчик в карточке; мало (aw.clean_rides, 3) или рано (aw.legacy_days, 14 дней от
    первого) — следующий заезд по чек-листу; хватает — пункт «удалить легаси» (18.11: один проезд — не показатель)."""
    card = units.get(ctx.ledger, unit, "aw") or {}
    rides = [r for r in card.get("clean_rides") or [] if r.get("bag") != res.get("bag")] + [
        {"bag": res.get("bag", ""), "at": time.time()}
    ]
    units.put(ctx.ledger, unit, "aw", {**card, "clean_rides": rides}, dry=ctx.dry_run)
    need = int(ctx.settings.get("aw.clean_rides", 3))
    days = float(ctx.settings.get("aw.legacy_days", 14))
    if len(rides) >= need and time.time() - rides[0]["at"] >= days * 86400:
        add(
            ctx,
            unit,
            "aw_legacy_rm",
            node,
            f"удалить легаси {node}: {len(rides)} чистых заездов",
            owner=DAEMON,
            src="aw",
        )
    else:
        add(  # ref с номером заезда: текущий пункт ещё открыт, тот же ref его бы обновил, а не завёл следующий
            ctx,
            unit,
            "ride_check",
            f"{node}#{len(rides) + 1}",
            f"заезд {node} по чек-листу ({len(rides) + 1}/{need}; легаси — не раньше {days:g} дн. от первого)",
            owner=ME,
            src="aw",
        )


def aw_legacy_rm(ctx, unit: str, node: str) -> str:
    """N чистых заездов → рецепт aw.legacy_rm в сессию задачи; легаси-ноды (фабрики `<ключ>_legacy`) нет — закрыт."""
    from orchestrator.core.services.aw import migration as aw_migration
    from orchestrator.agents.shared import prompts

    gl = ctx.services.gitlab
    mrs = [m for m in gl.mrs_for_ticket(unit, repo=aw_migration.PROJECT) if m.get("mine") is True]
    src = aw_migration.fetch(ctx, "!" + mrs[0]["id"].rsplit("!", 1)[-1] if mrs else "master")
    if src is None:
        return ""
    sw = aw_migration.switch_gate(src, node)
    if sw["legacy"] is None:
        return "легаси удалён, тест паритета — только aw"
    if _aw_busy(ctx, unit):
        return ""
    card = units.get(ctx.ledger, unit, "aw") or {}
    n = int((card.get("tries") or {}).get("legacy_rm", 0))
    if n >= 2:
        ctx.report(unit, f"❗ к тебе: {unit} — легаси {node} не удалился за 2 попытки", once=f"aw:{unit}:legacy_rm")
        return ""
    rides = card.get("clean_rides") or []
    req = prompts.render(
        "aw.legacy_rm",
        var=node,
        base=sw["base"],
        legacy=", ".join(card.get("legacy_files") or []) or "(файлы легаси-ноды — см. паспорт)",
        test=card.get("contract_test", ""),
        rides=f"{len(rides)} заездов: " + ", ".join(r.get("bag", "") for r in rides),
    )
    runs = int(card.get("runs", 0)) + 1
    _queue_stage(ctx, unit, f"aw.legacy_rm:{n}.{runs}", req)
    units.put(
        ctx.ledger,
        unit,
        "aw",
        {**card, "tries": {**(card.get("tries") or {}), "legacy_rm": n + 1}, "runs": runs, "queued_at": time.time()},
        dry=ctx.dry_run,
    )
    return ""


def _queue_stage(ctx, unit: str, tag: str, request: str) -> None:
    """Следующая ступень формулы — в сессию задачи (task.resume, итог — в тикет и мне)."""
    from orchestrator.agents.work import queue

    queue.enqueue(ctx, RESUME_KIND, f"{unit}@{tag}", {"ticket": unit, "request": request, "source": "auto"})
