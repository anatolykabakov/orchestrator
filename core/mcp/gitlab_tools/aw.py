"""AW-миграция atom_app: инвентарь паблишеров, статус нод, паспорт ноды."""

from __future__ import annotations

from orchestrator.core.mcp.gitlab_tools import common as C
from orchestrator.core.mcp.gitlab_tools.common import _STR
from orchestrator.core.mcp.gitlab_tools.orc import _orc_ctx


def _aw_publishers(a):
    from orchestrator.core.services.aw import inventory as inv

    rep = inv.load()
    if not rep:
        return "отчёта нет: python3 -m orchestrator.core.services.aw.inventory adas (скан всех реп, минуты)"
    text = inv.render(rep, only_legacy=str(a.get("all", "")).lower() not in ("1", "true", "да"))
    q = str(a.get("filter") or "").strip().lower()
    if q:
        head, rows = text.split("\n")[:2], text.split("\n")[2:]
        text = "\n".join(head + [r for r in rows if q in r.lower()])
    return text


def _aw_src(ref: str):
    from orchestrator.core.services.aw import migration as aw_migration

    return aw_migration.fetch(_orc_ctx(), ref or "master")


def _aw_passport(a):
    from orchestrator.core.services.aw import migration as aw_migration

    src = _aw_src(a.get("ref", ""))
    if not src:
        return "не получил adcu на этом ref (нет клона демона или fetch упал)"
    p = aw_migration.passport(src, a.get("node", ""))
    return (
        aw_migration.render_passport(p) if p else f"ноды «{a.get('node')}» в atom_app нет (имя, ключ конфига или класс)"
    )


def _aw_status(a):
    from orchestrator.core.services.aw import migration as aw_migration

    src = _aw_src(a.get("ref", ""))
    if not src:
        return "не получил adcu на этом ref (нет клона демона или fetch упал)"
    rows = aw_migration.status(src.show(aw_migration.MAIN))
    try:
        epics = C._jira().search('project = ADAS AND labels = "aw-node-migration" AND issuetype = Epic', limit=100)
    except Exception:  # noqa: BLE001 — без Jira статус всё равно полезен
        epics = []
    return aw_migration.render_status(rows, src.sha(), aw_migration.epic_map(rows, epics))


TOOLS = {
    "aw_publishers": (
        {"filter": _STR, "all": _STR},
        [],
        "Инвентарь паблишеров AppWare по ВСЕМ репам adas (скан кода, не поиск по одной репе): где легаси "
        "CreatePublisher (нетипизированный, Publish(std::string)) в рабочем коде, сколько уже CreateTypedPublisher, "
        "Protocol::MQTT, AccessibleMqttPublish, где (файл:строка). filter — подстрока пути репы; all=1 — и без легаси.",
        _aw_publishers,
    ),
    "aw_status": (
        {"ref": _STR},
        [],
        "AW-миграция atom_app (adcu, ROADMAP ADAS-52330) кодом: все ноды — мигрирована / с хвостами (AW-нода, но "
        "легаси-цикл ещё вызывает её вручную) / легаси, сколько ручных вызовов, эпик и его статус, расхождения "
        "«эпик закрыт, а гейт красный». ref: master (по умолчанию), «!N» — MR, ветка. «Что по AW-миграции» — отсюда.",
        _aw_status,
    ),
    "aw_node_passport": (
        {"node": _STR, "ref": _STR},
        ["node"],
        "Паспорт ноды atom_app для переезда на AW: ключ конфига, регистрация, КАЖДЫЙ вызов из легаси-цикла "
        "atomApptoCAN_node.cpp со строкой и функцией, входные CAN-кадры (есть ли на шине BSW AW-адаптера), мосты, "
        "файлы, потоки, тесты, гейт критерия ADAS-52330. node — rc, RCNode, rc_node. Перед планом переезда — это, "
        "а не поиск по файлу.",
        _aw_passport,
    ),
}
