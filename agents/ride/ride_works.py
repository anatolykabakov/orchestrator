"""Работы для наката: мои готовые MR, сгруппированные по тикету (18.11: «пакет в своей репе как LMB, MR в adcu или
кросс-репо — одним коммитом в ветку наката»). Сборки здесь нет: MR adcu собирает от master его CI, пакет — CI пакета;
целевая сборка одна — на ветке наката, перед push (care/ride/ride_pin.ride_work, на пост бота — agents/ride/ride_bot).

Готова: MR не Draft, без конфликтов; adcu — пайплайн зелёный (AW-задача — ещё и гейт формулы); пакет, который adcu
пинует в conanfile, — сборка MR опубликована (`@atom/mr-N`). Любой MR работы не готов (adcu или пакета) — ждёт
вся работа, иначе в накат ушла бы её часть.
"""

from __future__ import annotations

import re

from orchestrator.core.services import units

_KEY = re.compile(r"[A-Z][A-Z0-9]+-\d+")


def works(ctx, conanfile: str, include_blocked: bool = False) -> dict[str, dict]:
    """Мои готовые MR по работам: {тикет: {"adcu": MR|None, "pkgs": [{mr, refs}], "title"}}."""
    from orchestrator.core.services.aw.migration import PROJECT
    from orchestrator.agents.ride import ride_pin

    gl = ctx.services.gitlab
    names = ctx.settings.get("fix_pipeline.publish_jobs", ["publish", "cpp_publish"]) or []
    pinned = ride_pin.pinned(conanfile)
    subs: dict[str, str] | None = None  # сабмодули adcu — лениво, только если среди MR есть не-adcu
    out: dict[str, dict] = {}
    for m in gl.open_mrs(None) or []:
        if m.get("mine") is not True or m.get("draft") or m.get("has_conflicts"):
            continue
        status = (m.get("pipeline") or {}).get("status", "")
        found = _KEY.search(f"{m.get('title', '')} {m.get('branch', '')}")
        key = found.group(0) if found else m["id"]
        w = out.setdefault(key, {"adcu": None, "pkgs": [], "title": ""})
        if m["project"] == PROJECT:
            aw = units.get(ctx.ledger, key, "aw") or {}
            if status == "success" and (not aw or aw.get("gate") == "green"):
                w["adcu"], w["title"] = m, m.get("title", "")
            else:
                w["blocked"] = f"{m['id'].rsplit('/', 1)[-1]}: " + (
                    "гейт формулы не зелёный" if aw and aw.get("gate") != "green" else f"пайплайн {status or '—'}"
                )
            continue
        if subs is None:
            subs = ride_pin.sub_paths(ctx)
        if m["project"] in subs:  # сабмодуль adcu (atom_addon): едет сдвигом ссылки на голову MR
            if status == "success":
                w.setdefault("subs", []).append({"mr": m, "path": subs[m["project"]]})
                w["title"] = w["title"] or m.get("title", "")
            else:
                w["blocked"] = f"{m['id'].rsplit('/', 1)[-1]}: пайплайн {status or '—'}"
            continue
        dep = m["project"].rsplit("/", 1)[-1] in pinned  # репа пакета, который adcu пинует (navigation, LMB, …)
        refs = []
        if status in ("success", "manual"):
            refs = [p["ref"] for p in gl.published(m["id"], names) if ride_pin._name(p["ref"]) in pinned]
        if refs:
            w["pkgs"].append({"mr": m, "refs": refs})
            w["title"] = w["title"] or m.get("title", "")
        elif dep:  # MR пакета работы ещё без сборки — без него работа неполная (navigation!418, 18.11)
            w["blocked"] = f"{m['id'].rsplit('/', 1)[-1]}: пакет MR ещё не опубликован (пайплайн {status or '—'})"
    # работа без готового — не работа; MR adcu не готов — вся работа ждёт (пины без кода ноды не катаем)
    return {
        k: w
        for k, w in out.items()
        if (w["adcu"] or w["pkgs"] or w.get("subs")) and (include_blocked or not w.get("blocked"))
    }


def mrs_of(w: dict) -> list[dict]:
    return (
        ([w["adcu"]] if w.get("adcu") else [])
        + [p["mr"] for p in w.get("pkgs") or []]
        + [s["mr"] for s in w.get("subs") or []]
    )


def refs_of(w: dict) -> list[str]:
    return [r for p in w.get("pkgs") or [] for r in p["refs"]]


def clashes(ws: dict[str, dict]) -> dict[str, list[str]]:
    """Один пакет в нескольких работах (LMB !182 в ADAS-52713 и !150 в ADAS-52774): в ветке один пин → {пакет: [тикеты]}."""
    from orchestrator.agents.ride import ride_pin

    by: dict[str, set] = {}
    for key, w in ws.items():
        for r in refs_of(w):
            by.setdefault(ride_pin._name(r), set()).add(key)
    return {n: sorted(ks) for n, ks in by.items() if len(ks) > 1}
