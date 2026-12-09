"""Чек-лист заезда задачи AW-миграции и разбор бэга по нему (ROADMAP AW, S8 и S9). Заезд делает человек.

Чек-лист кодом, без модели:
- «записать» — топики ноды из паспорта + телеметрия; сверка с конфигами рекордера atomset_engine_v2
  (`atomset_engine/configs/base/*.json`, `topicsConfig`): в каких есть, какой выбрать в Trip Manager, чего нет нигде;
- «проверить» — шаблон по классу ноды (CAN-сервис, ADAS-функция, восприятие, парковка) + общее для всех;
- «отметить» — время сценариев, ожидаемое против фактического.
Разбор бэга: есть ли в бэге топики раздела «записать» (без скачивания, по индексу архива); итог — карточке задачи
и мне; ручные пункты — открытыми пунктами «я».
"""

from __future__ import annotations

import json
import re

from orchestrator.core.services import units

RECORDER = "adas/atomset_engine_v2"
CONFIGS = "atomset_engine/configs/base"
TELEMETRY = ["NodeHealth", "PerfStats", "LinuxStats"]

TEMPLATES = {
    "can": [
        "поднять ноду: NodeHealth «в норме» с первых секунд, нет перезапусков",
        "переключить режимы, на которые нода реагирует (зажигание, передача, кнопки) — выход как раньше",
        "если нода пишет в исходящий CAN-кадр — кадр на шине корректен (CAN-лог), DA/FCW не сбились",
    ],
    "adas": [
        "сценарии срабатывания: сближение с целью / торможение (полигон или стенд) — срабатывает как раньше",
        "маршрут без целей: ложных срабатываний нет",
        "задержка от входа до команды не выросла; общий исходящий кадр с DA не сбит (DA рулит как раньше)",
    ],
    "perception": [
        "объекты/выход стабильны: нет пропаданий и мерцания, частота как раньше",
        "DA на этой сборке ведёт себя как раньше (cipv, рулёжка) — A/B с прошлым заездом",
    ],
    "parking": [
        "парковка в разметке и без: места находятся, занятость верная",
        "карта парковки и препятствия как раньше; парковка проходит до конца",
    ],
}
COMMON = [
    "загрузка CPU и ядер не выросла (PerfStats / LinuxStats против прошлого заезда)",
    "время старта atom_app и ноды не выросло",
]


def node_class(p: dict) -> str:
    v = p["var"]
    if re.match(r"(fcw|aeb|fcd)", v):
        return "adas"
    if re.match(r"(uss|pmb|cbd|arc_occlusion|parking)", v):
        return "parking"
    if any(
        i["frame"] in ("CameraImage", "FT_TDA4_FrontRadarObjectData", "FT_TDA4_CornerRadarObjectData")
        or i["frame"].startswith("S_Vision")
        for i in p["inputs"]
    ) or re.match(r"(dof|monobase|dfl|radar|sof|raw)", v):
        return "perception"
    return "can"


def _suffix(topic: str) -> str:
    parts = [x for x in topic.strip("/").split("/") if x and x != "#"]
    return "/".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else "")


def recorder_configs(gl) -> dict[str, list[str]]:
    """Конфиги рекордера: имя файла → ключи topicsConfig (GitLab API, master atomset_engine_v2)."""
    enc = RECORDER.replace("/", "%2F")
    tree = gl.cli.json("GET", f"/api/v4/projects/{enc}/repository/tree?path={CONFIGS}&per_page=100") or []
    out = {}
    for t in tree:
        if not t["name"].endswith(".json"):
            continue
        try:
            raw = gl.raw_file(RECORDER, f"{CONFIGS}/{t['name']}", "master")
            out[t["name"]] = list((json.loads(raw).get("topicsConfig") or {}).keys())
        except Exception:  # noqa: BLE001 — битый/недоступный конфиг пропускаем
            continue
    return out


def match_recorder(topics: list[str], configs: dict[str, list[str]]) -> list[dict]:
    """Топик ноды → в каких конфигах рекордера он есть (сверка по двум последним сегментам имени)."""
    out = []
    for t in topics:
        sfx = _suffix(t)
        hits = sorted(
            name
            for name, keys in configs.items()
            if sfx and any(_suffix(k) == sfx or k.endswith("/" + sfx) for k in keys)
        )
        keys = sorted({k for name in hits for k in configs[name] if _suffix(k) == sfx or k.endswith("/" + sfx)})
        out.append({"topic": t, "configs": hits, "recorder_keys": keys[:3]})
    return out


def build(p: dict, configs: dict[str, list[str]] | None) -> dict:
    """Чек-лист по паспорту: {record, check, note, class, trip_manager}."""
    rec = (
        match_recorder(p["topics"], configs)
        if configs
        else [{"topic": t, "configs": [], "recorder_keys": []} for t in p["topics"]]
    )
    found = [r for r in rec if r["configs"]]
    pick = sorted({c for r in found for c in r["configs"]}, key=lambda c: (c != "adas_full.json", c))
    cls = node_class(p)
    check = [{"id": f"c{i + 1}", "what": w, "auto": False} for i, w in enumerate(TEMPLATES[cls] + COMMON)]
    check.insert(0, {"id": "c0", "what": "все топики раздела «записать» есть в бэге, без дыр", "auto": True})
    return {
        "node": p["var"],
        "class": cls,
        "record": rec,
        "telemetry": TELEMETRY,
        "trip_manager": [c for c in pick if c != "adas_full.json"][:2]
        or (["adas_full.json"] if "adas_full.json" in pick else []),
        "check": check,
        "note": ["время начала и конца каждого сценария", "что видели против ожидаемого — по пунктам «проверить»"],
    }


def render(cl: dict) -> str:
    """Чек-лист человеку (тред бота, тикет)."""
    lines = [f"**Чек-лист заезда — {cl['node']}** ({cl['class']})"]
    tm = ", ".join(f"`{c}`" for c in cl["trip_manager"]) or "нужного конфига нет — добавить топики в atomset_engine_v2"
    lines.append(f"Записать (Trip Manager: {tm}):")
    for r in cl["record"]:
        mark = "✅" if r["configs"] else "❗ нет в рекордере"
        lines.append(f"- `{r['topic']}` {mark}")
    lines.append(f"- телеметрия: {', '.join(cl['telemetry'])}")
    lines.append("Проверить на машине:")
    lines += [f"- {c['id']}: {c['what']}" + (" (по бэгу — оркестратор)" if c["auto"] else "") for c in cl["check"]]
    lines.append("Отметить: " + "; ".join(cl["note"]))
    return "\n".join(lines)


def make(ctx, key: str, p: dict) -> dict:
    """Собрать чек-лист задачи, положить в карточку (ride_checklist), вернуть."""
    try:
        configs = recorder_configs(ctx.services.gitlab)
    except Exception:  # noqa: BLE001 — без рекордера чек-лист всё равно нужен
        configs = None
    cl = build(p, configs)
    units.put(ctx.ledger, key, "ride_checklist", {**cl, "text": render(cl)}, dry=ctx.dry_run)
    return cl


def check_bag(topics_in_bag: list[dict], cl: dict) -> dict:
    """Раздел «записать» против топиков бэга (индекс архива): {present, missing, ok}."""
    names = [t["topic"] for t in topics_in_bag]
    present, missing = [], []
    for r in cl["record"]:
        sfx = _suffix(r["topic"])
        hit = next((t for t in topics_in_bag if _suffix(t["topic"]) == sfx or t["topic"].endswith("/" + sfx)), None)
        (present if hit else missing).append({"topic": r["topic"], "files": hit["files"] if hit else 0})
    tele = [x for x in cl["telemetry"] if not any(x in n for n in names)]
    return {"present": present, "missing": missing, "telemetry_missing": tele, "ok": not missing and not tele}


def render_bag(bag: str, res: dict, cl: dict) -> str:
    head = "✅ запись полная" if res["ok"] else "❗ запись неполная"
    lines = [f"**Разбор заезда {bag} — {cl['node']}**: {head}"]
    lines += [f"- ✅ `{x['topic']}` ({x['files']} сообщ.)" for x in res["present"]]
    lines += [f"- ❗ нет `{x['topic']}`" for x in res["missing"]]
    lines += [f"- ❗ нет телеметрии {t}" for t in res["telemetry_missing"]]
    manual = [c for c in cl["check"] if not c["auto"]]
    if manual:
        lines.append("Ждут тебя (что видели на машине): " + "; ".join(f"{c['id']} {c['what']}" for c in manual))
    return "\n".join(lines)
