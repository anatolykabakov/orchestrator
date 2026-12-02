"""Инвентарь паблишеров AppWare по всем репам GitLab: где ещё легаси (нетипизированный `CreatePublisher`,
`Publish(std::string)`), где уже `CreateTypedPublisher<T>`, где MQTT.

20.11: бот не смог собрать «все функции ADAS, которые надо перевести на типизированные паблишеры» — поиска по
всему GitLab нет (blob-search без Elasticsearch — только внутри одной репы, а реп под adas — ~900). Скан —
код: по каждой репе группы серверный поиск, сводка по репам, рабочий код отдельно от тестов. Минуты; результат
— var/reports/aw-publishers.json, бот читает его инструментом aw_publishers (MCP orcgitlab).

Запуск: python3 -m orchestrator.services.aw.inventory [группа ...]   (по умолч. adas)
"""

from __future__ import annotations

from orchestrator import paths
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

REPORT = os.path.join(paths.ROOT, "var", "reports", "aw-publishers.json")
PROBE = "CreatePublisher"  # есть в репе — это нода AW (легаси или typed: CreateTypedPublisher тоже матчится)
QUERIES = {
    "legacy": "CreatePublisher",
    "typed": "CreateTypedPublisher",
    "mqtt": "Protocol::MQTT",
    "accessible": "AccessibleMqttPublish",
}
_TEST = re.compile(r"(^|/)(tests?|testing|mocks?|examples?|tools)/|_test\.|test_|\.md$", re.I)
_LEGACY = re.compile(r"(?<![\w:])(?:\w+(?:\.|->|::))*CreatePublisher\s*\(")


class ScanError(Exception):
    pass


def _hits(gl, project: str, query: str, tries: int = 4) -> list[tuple[str, int, str]]:
    """Совпадения в репе. 403/404 (пустая/закрытая) — []; прочее (429, 5xx, таймаут) — повтор с паузой, потом
    ScanError: 20.11 первый скан в 12 потоков молча потерял ahb/sfs/ldw — ошибки считались «совпадений нет»."""
    for i in range(tries):
        try:
            return gl.grep(project, query, None, 300)
        except Exception as e:  # noqa: BLE001
            code = int(getattr(e, "code", 0) or 0)
            if code in (403, 404):
                return []
            if i == tries - 1:
                raise ScanError(f"{type(e).__name__} {code or ''}".strip()) from e
            time.sleep(2 * (i + 1))
    return []


def scan_project(gl, project: str) -> dict | None:
    try:
        return _scan_project(gl, project)
    except ScanError as e:
        return {"project": project, "error": str(e)}


def _cpp(gl, project: str) -> bool:
    """Ноды AppWare — C++: репы без C/C++ (данные, Python, helm) не ищем — серверный поиск в больших репах идёт
    по 20+ с, а языки — один дешёвый запрос."""
    try:
        langs = gl.cli.json("GET", f"/api/v4/projects/{gl._enc(project)}/languages") or {}
    except Exception:  # noqa: BLE001 — не узнали — ищем
        return True
    return any(k in langs for k in ("C++", "C"))


def _scan_project(gl, project: str) -> dict | None:
    if getattr(gl, "live", False) and not _cpp(gl, project):
        return None
    if not _hits(gl, project, PROBE) and not _hits(gl, project, "AccessibleMqttPublish"):
        return None
    row = {"project": project, "src": {}, "tests": {}, "where": []}
    for kind, q in QUERIES.items():
        for path, line, text in _hits(gl, project, q):
            n = len(_LEGACY.findall(text)) if kind == "legacy" else text.count(q)
            if not n:
                continue
            side = "tests" if _TEST.search(path) else "src"
            row[side][kind] = row[side].get(kind, 0) + n
            if side == "src" and kind in ("legacy", "accessible"):
                row["where"].append(f"{path}:{line}")
    row["where"] = sorted(set(row["where"]))[:30]
    return row


def scan(gl, groups=("adas",), workers: int = 6, log=print) -> dict:
    projects = sorted({p for g in groups for p in gl.group_projects(g, limit=5000)})
    log(f"aw_inventory: реп {len(projects)}")
    t0, rows = time.time(), []
    with ThreadPoolExecutor(workers) as ex:
        for i, r in enumerate(ex.map(lambda p: scan_project(gl, p), projects), 1):
            if r:
                rows.append(r)
            if i % 100 == 0:
                log(f"aw_inventory: {i}/{len(projects)}, с паблишерами {len(rows)}")
    failed = [r["project"] for r in rows if "error" in r]
    rows = [r for r in rows if "error" not in r]
    if failed:  # второй заход — по одной, без параллели
        log(f"aw_inventory: не прочитались {len(failed)} — повторяю по одной: {', '.join(failed)}")
        for p in failed[:]:
            r = scan_project(gl, p)
            if r is None or "error" not in r:
                failed.remove(p)
                if r:
                    rows.append(r)
    rows.sort(key=lambda r: (-r["src"].get("legacy", 0), r["project"]))
    return {
        "at": time.time(),
        "groups": list(groups),
        "projects": len(projects),
        "took_s": int(time.time() - t0),
        "rows": rows,
        "failed": failed,
    }


def save(report: dict, path: str = REPORT) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    return path


def render(report: dict, only_legacy: bool = True) -> str:
    """Таблица для чата: репа — легаси в коде / typed / MQTT / тесты, где."""
    age_h = (time.time() - report.get("at", 0)) / 3600
    rows = [
        r for r in report.get("rows", []) if not only_legacy or r["src"].get("legacy") or r["src"].get("accessible")
    ]
    out = [
        f"Скан {', '.join(report.get('groups', []))}: реп {report.get('projects')}, с паблишерами AW "
        f"{len(report.get('rows', []))}, данные {age_h:.0f} ч назад (дефолтные ветки)"
        + (
            f"; НЕ просканированы ({len(report['failed'])}): {', '.join(report['failed'][:20])}"
            if report.get("failed")
            else ""
        )
        + ".",
        "репа | легаси CreatePublisher (код) | typed | Protocol::MQTT | AccessibleMqttPublish | легаси в тестах | где",
    ]
    for r in rows:
        s, t = r["src"], r["tests"]
        out.append(
            f"{r['project']} | {s.get('legacy', 0)} | {s.get('typed', 0)} | {s.get('mqtt', 0)} | "
            f"{s.get('accessible', 0)} | {t.get('legacy', 0)} | {', '.join(r['where'][:6])}"
        )
    return "\n".join(out)


def load(path: str = REPORT) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def main(argv=None):
    from orchestrator.services.gitlab_api.live import GitlabLive

    groups = tuple((argv if argv is not None else sys.argv[1:]) or ["adas"])
    rep = scan(GitlabLive(), groups)
    print(save(rep))
    print(render(rep))


if __name__ == "__main__":
    main()
