"""Демон и окружение: состояние и очередь демона, NetBird, сборка в клоне демона (build_check), ветка наката."""

from __future__ import annotations

import os
from orchestrator.core.services import identity
from orchestrator.core.services.vcs.repo import git as run_git
from orchestrator.core.mcp.gitlab_tools import common as C
from orchestrator.core.mcp.gitlab_tools.common import _NUM, _STR


def _orc_ctx():
    """Лёгкий контекст оркестратора для тулз возможностей: настройки демона, GitLab, ledger (путь — для локов репы,
    общих с демоном). Лог молчит — stdout занят протоколом MCP."""
    from types import SimpleNamespace

    from orchestrator.core.mcp.orc_state import ledger_path

    quiet = SimpleNamespace(info=lambda *a, **k: None, warn=lambda *a, **k: None, debug=lambda *a, **k: None)
    return SimpleNamespace(
        settings=identity.settings(),
        services=SimpleNamespace(gitlab=C._gl(), git=None, jira=None, mattermost=None),
        log=quiet,
        ledger=SimpleNamespace(path=ledger_path()),
        dry_run=True,
    )


def _ride_branch(a):
    from orchestrator.agents.ride import ride_pin

    branch = ride_pin.branch_of(a.get("branch", ""))
    if not branch:
        return "нужна накатная ветка adcu: test/Г.Н.N или temp/…"
    return ride_pin.facts(_orc_ctx(), branch) or f"ветки {branch} в adcu нет (или fetch упал)"


def _netbird(a):
    """26.11: VPN слетел — ссылку на вход давал только сторож на хосте (а он не был установлен), человек шёл в
    терминал с sudo. Теперь ссылку отдаёт чат (qwen в MM, opencode): core/services/integrations/netbird."""
    from orchestrator.core.services.integrations import netbird

    wait = min(300.0, float(a.get("wait") or 0)) if str(a.get("wait") or "0").replace(".", "", 1).isdigit() else 0.0
    return netbird.render(netbird.check(wait))


def _filter_supported(project: str, path: str) -> bool:
    """Скрипт verify репы гоняет тесты через ctest_retry (_ctest.sh, напрямую или через _conan.sh) — ORC_TEST_FILTER
    в нём работает."""
    import re

    from orchestrator.core.services.vcs.build_gate import verify_cmd

    cmd, _ = verify_cmd(identity.settings(), project, path)
    for script in re.findall(r"\S+\.sh", cmd or ""):
        try:
            with open(script, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        if "ctest_retry" in text or "_conan.sh" in text:
            return True
    return False


def _build_locked(project: str, build) -> bool:
    """Сборка build_check под repo_lock репы, если он свободен: соседняя джоба не начнёт ensure_repo (checkout -f,
    clean) посреди сборки (аудит 28.11).
    shortcut: лок занят — собираем как раньше. MCP — отдельный процесс, а ход модели идёт внутри repo_lock своей
    джобы: «занят своей» (обычный случай) не отличить от «занят соседней», пока в MCP не приходит id хода."""
    from orchestrator import paths
    from orchestrator.core.services.vcs.checkout import RepoBusy
    from orchestrator.core.services.vcs.repo import repo_lock

    try:
        with repo_lock(os.path.join(paths.ROOT, "var", "locks"), project, wait=False):
            return build()
    except RepoBusy:
        return build()


def _build_check(a):
    """Сборка и тесты системой репы (тот же verify, что гейт перед push) в клоне демона — в ходе починки модель
    видит свежий результат сама, без отдельного хода (21.11 ADAS-55324: единственный ход ушёл на ошибку
    компиляции, упавший тест модель так и не увидела). Только клоны демона (.orc/…), ничего не коммитит."""
    import re
    import subprocess

    from orchestrator.core.services.vcs.repo import red_excerpt
    from orchestrator.core.services.vcs.repo import build_ok, last_build_log, last_build_log_path, red_reason

    path = os.path.realpath(os.path.expanduser(a.get("path", "")))
    if "/.orc/" not in path + "/" or not os.path.isdir(os.path.join(path, ".git")):
        return "path — клон демона с правкой (…/.orc/<репа>), как в задании; ручные чекауты не собираю"
    url = run_git(path, "remote", "get-url", "origin").stdout
    m = re.search(r"[:/]((?:[\w.-]+/)+[\w.-]+?)(?:\.git)?\s*$", url.strip())
    if not m:
        return f"не понял репу по origin {url.strip()!r}"
    project = m.group(1).split("gitlab.int.e-kama.com/")[-1]
    quiet = type("Q", (), {"info": lambda *x, **k: None, "warn": lambda *x, **k: None})()
    tests = str(a.get("tests") or "").strip()
    only = f" (только тесты по фильтру {tests!r}; перед push оркестратор прогонит все)" if tests else ""
    green = _build_locked(
        project, lambda: build_ok(identity.settings(), project, path, quiet, require=True, test_filter=tests)
    )
    if tests and not _filter_supported(project, path):
        # verify этой репы не идёт через ctest_retry (_ctest.sh) — фильтр не применился, прогнан весь набор (аудит 28.11)
        only = " (фильтр тестов этой репой не поддерживается — прогнаны все тесты)"
    if green:
        # verify репы может печатать итог корпуса (LMB: A/B против master, гейты) — модели нужны эти цифры
        # (27.11 lmb!195: «A/B по 48 кейсам против master» — модель не могла их получить)
        text = last_build_log(project)
        i = text.find("=== A/B")
        i = i if i >= 0 else text.find("=== гейты")
        extra = ""
        if i >= 0:
            extra = text[i:]
            if len(extra) > 6000:
                extra = extra[:6000] + f"\n… обрезано — полный лог: {last_build_log_path(project)}"
            extra = "\n\n" + extra
        return f"{project}: сборка и тесты зелёные{only}{extra}"
    text = last_build_log(project)
    # 26.11 (ревью сессий 25.11, 55515): выдержка 12 тыс. знаков, потом тот же лог grep/read ещё раз. Сначала —
    # список упавших тестов, выдержка — до 5 тыс. (ошибки компиляции идут первыми), остальное — в полном логе
    failed = list(dict.fromkeys(re.findall(r"\[  FAILED  \] (\S+)", text)))
    excerpt = red_excerpt(text)
    if len(excerpt) > 5000:
        excerpt = excerpt[:5000] + "\n… выдержка обрезана — дальше в полном логе"
    return (
        f"{project}: КРАСНАЯ{only} — {red_reason(text) or 'см. лог'}\n"
        + (f"упали тесты: {', '.join(failed[:20])}\n" if failed else "")
        + f"полный лог: {last_build_log_path(project)} (читай read/grep диапазонами)\n\n{excerpt}"
    )


def _conan_include(a):
    """28.11 (ревью сессий: ~15 вызовов ls/glob/grep по /workspace/.conan2/p ради «какой хэш-каталог — какой пакет»,
    в каждом втором ревью с 25.11): пакет → его include в кеше conan — по БД кеша (p/cache.sqlite3) и conan.lock
    клона. Только чтение."""
    import json
    import sqlite3
    from contextlib import closing

    home = os.environ.get("CONAN_HOME") or os.path.expanduser("~/.conan2")
    name = str(a.get("name") or "").strip()
    # пустой path — без лока (realpath("") — cwd процесса MCP, там мог лежать чужой conan.lock; аудит 28.11)
    path = os.path.realpath(os.path.expanduser(str(a["path"]))) if a.get("path") else ""
    candidates = (os.path.join(path, "conan", "conan.lock"), os.path.join(path, "conan.lock")) if path else ()
    lock = next((p for p in candidates if os.path.isfile(p)), "")
    refs: list[str] = []
    if lock:
        try:
            with open(lock, encoding="utf-8") as f:
                d = json.load(f)
            refs = [r.split("#", 1)[0] for r in (d.get("requires") or []) + (d.get("build_requires") or [])]
        except (OSError, ValueError):
            refs = []
    if name:
        refs = [r for r in refs if name.lower() in r.split("/", 1)[0].lower()]
    try:
        db = sqlite3.connect(f"file:{home}/p/cache.sqlite3?mode=ro", uri=True)
    except sqlite3.Error as e:
        return f"кеш conan не открыт ({home}/p/cache.sqlite3): {e}"
    with closing(db):
        if not refs:  # без лока или пакета в нём нет — последние версии в кеше по имени
            if not name:
                return "нужен path (клон с conan.lock) или name (пакет, напр. adas-spec)"
            refs = [
                r
                for (r,) in db.execute(
                    "SELECT reference FROM packages WHERE substr(reference, 1, ?) = ? "
                    "GROUP BY reference ORDER BY MAX(timestamp) DESC LIMIT 5",
                    (len(name) + 1, f"{name}/"),
                )
            ]
        out = []
        for ref in sorted(set(refs)):
            dirs = []
            for (rel,) in db.execute("SELECT path FROM packages WHERE reference = ? ORDER BY timestamp DESC", (ref,)):
                pkg = f"{home}/p/{rel}"
                inc = next((x for x in (f"{pkg}/p/include", f"{pkg}/include") if os.path.isdir(x)), "")
                if inc and inc not in dirs:
                    dirs.append(inc)
            if dirs:
                out.append(f"{ref} → {dirs[0]}" + (f" (ещё сборок: {len(dirs) - 1})" if len(dirs) > 1 else ""))
            else:
                out.append(f"{ref} → в кеше нет собранного пакета")
    if not out:
        return "ничего не нашлось"
    return f"по {os.path.relpath(lock, path) if lock else 'кешу'}:\n" + "\n".join(out[:60])


TOOLS = {
    "netbird": (
        {"wait": _NUM},
        [],
        "Корп-VPN NetBird (доступ к GitLab/Jira): статус; не подключён — сам запускает вход и возвращает "
        "SSO-ссылку — отдай её человеку дословно (он открывает, входит atom.team + 2ФА, сеть поднимается сама). "
        "wait=N — подождать подключения до N секунд (≤300) после того, как человек вошёл.",
        _netbird,
    ),
    "build_check": (
        {"path": _STR, "tests": _STR},
        ["path"],
        "Собрать и прогнать тесты системой репы (тот же verify, что гейт перед push) в клоне демона path "
        "(…/.orc/<репа>) с твоей правкой: зелёная или что упало + путь к полному логу. Долго (минуты) — "
        "только после правки, чтобы проверить её; ничего не коммитит. local_map_builder: ещё корпус как CI "
        "dataset_check (гейты) и A/B против текущего master (run_dataset --compare, в ответе) — так и снимай A/B; "
        "первый прогон на новом sha master дольше (разово собирает master). tests — регэксп имён тестов (ctest -R, "
        "у gtest — Suite.Test, напр. 'LegacyPublisherDeduplicationTest|EqualIfComparable'): сборка та же, но "
        "гоняются только они и без корпуса — для итераций по одному тесту; запускать бинарники тестов самому "
        "нельзя (shell). Итог хода всё равно проверяет полный прогон перед push.",
        _build_check,
    ),
    "conan_include": (
        {"path": _STR, "name": _STR},
        [],
        "Где в кеше conan лежат заголовки зависимостей: пакет/версия → каталог include (из БД кеша, без перебора "
        "хэш-каталогов /workspace/.conan2/p). path — клон (…/.orc/<репа>): версии из его conan.lock; name — "
        "фильтр по имени пакета (adas-spec, appware…); только name — последние версии в кеше. Дальше read/grep "
        "по выданному каталогу.",
        _conan_include,
    ),
    "orc_status": (
        {"ticket": _STR},
        [],
        "Что оркестратор знает и делает по задачам — из его ledger, фактами. С ticket (ADAS-N): план демона и "
        "шаги, MR и сколько смержено, ревью задачи (пробелы), выводы анализа (чего нет, противоречия), очередь "
        "work и последние действия демона по тикету. Без ticket: мои тикеты одной строкой каждый, вопросы, "
        "ждущие команды владельца (закрой / в ревью / прими уроки), последние сбои джоб. Отвечая на «что по "
        "задаче / что ждёт меня / что сделал демон», бери это, а не память.",
        lambda a: __import__("orchestrator.core.mcp.orc_state", fromlist=["status"]).status(a.get("ticket") or ""),
    ),
    "orc_queue": (
        {},
        [],
        "Чем занят демон: задания work (идут и в очереди), джобы, которые идут сейчас, и последний прогон "
        "каждой джобы со статусом.",
        lambda a: __import__("orchestrator.core.mcp.orc_state", fromlist=["queue"]).queue(),
    ),
    "ride_branch": (
        {"branch": _STR},
        ["branch"],
        "Накатная ветка adcu (test/… | temp/…) фактами: коммиты против master в обе стороны (что едет, что из master "
        "не едет), пины conanfile против master и прошлого наката, открытые MR в ветку с конфликтом. «Что в ветке / "
        "чем отличается» — отсюда, не руками.",
        _ride_branch,
    ),
}
