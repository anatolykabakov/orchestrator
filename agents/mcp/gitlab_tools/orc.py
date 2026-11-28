"""Демон и окружение: состояние и очередь демона, NetBird, сборка в клоне демона (build_check), ветка наката."""

from __future__ import annotations

import os
from orchestrator.services import identity
from orchestrator.services.vcs.repo import git as run_git
from orchestrator.agents.mcp.gitlab_tools import common as C
from orchestrator.agents.mcp.gitlab_tools.common import _NUM, _STR


def _orc_ctx():
    """Лёгкий контекст оркестратора для тулз возможностей: настройки демона, GitLab, ledger (путь — для локов репы,
    общих с демоном). Лог молчит — stdout занят протоколом MCP."""
    from types import SimpleNamespace

    from orchestrator.agents.mcp.orc_state import ledger_path

    quiet = SimpleNamespace(info=lambda *a, **k: None, warn=lambda *a, **k: None, debug=lambda *a, **k: None)
    return SimpleNamespace(
        settings=identity.settings(),
        services=SimpleNamespace(gitlab=C._gl(), git=None, jira=None, mattermost=None),
        log=quiet,
        ledger=SimpleNamespace(path=ledger_path()),
        dry_run=True,
    )


def _ride_branch(a):
    from orchestrator.agents.care.ride import ride_pin

    branch = ride_pin.branch_of(a.get("branch", ""))
    if not branch:
        return "нужна накатная ветка adcu: test/Г.Н.N или temp/…"
    return ride_pin.facts(_orc_ctx(), branch) or f"ветки {branch} в adcu нет (или fetch упал)"


def _netbird(a):
    """26.11: VPN слетел — ссылку на вход давал только сторож на хосте (а он не был установлен), человек шёл в
    терминал с sudo. Теперь ссылку отдаёт чат (qwen в MM, opencode): services/integrations/netbird."""
    from orchestrator.services.integrations import netbird

    wait = min(300.0, float(a.get("wait") or 0)) if str(a.get("wait") or "0").replace(".", "", 1).isdigit() else 0.0
    if a.get("callback"):  # 28.11: человек прислал адрес localhost:53000/?code=… — довести вход на хосте
        return netbird.render(netbird.finish(str(a["callback"]), wait or 30))
    return netbird.render(netbird.check(wait))


def _build_check(a):
    """Сборка и тесты системой репы (тот же verify, что гейт перед push) в клоне демона — в ходе починки модель
    видит свежий результат сама, без отдельного хода (21.11 ADAS-55324: единственный ход ушёл на ошибку
    компиляции, упавший тест модель так и не увидела). Только клоны демона (.orc/…), ничего не коммитит."""
    import re
    import subprocess

    from orchestrator.services.vcs.repo import red_excerpt
    from orchestrator.services.vcs.repo import build_ok, last_build_log, last_build_log_path, red_reason

    path = os.path.realpath(os.path.expanduser(a.get("path", "")))
    if "/.orc/" not in path + "/" or not os.path.isdir(os.path.join(path, ".git")):
        return "path — клон демона с правкой (…/.orc/<репа>), как в задании; ручные чекауты не собираю"
    url = run_git(path, "remote", "get-url", "origin").stdout
    m = re.search(r"[:/]((?:[\w.-]+/)+[\w.-]+?)(?:\.git)?\s*$", url.strip())
    if not m:
        return f"не понял репу по origin {url.strip()!r}"
    project = m.group(1).split("gitlab.int.e-kama.com/")[-1]
    quiet = type("Q", (), {"info": lambda *x, **k: None, "warn": lambda *x, **k: None})()
    if build_ok(identity.settings(), project, path, quiet, require=True):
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
        return f"{project}: сборка и тесты зелёные{extra}"
    text = last_build_log(project)
    # 26.11 (ревью сессий 25.11, 55515): выдержка 12 тыс. знаков, потом тот же лог grep/read ещё раз. Сначала —
    # список упавших тестов, выдержка — до 5 тыс. (ошибки компиляции идут первыми), остальное — в полном логе
    failed = list(dict.fromkeys(re.findall(r"\[  FAILED  \] (\S+)", text)))
    excerpt = red_excerpt(text)
    if len(excerpt) > 5000:
        excerpt = excerpt[:5000] + "\n… выдержка обрезана — дальше в полном логе"
    return (
        f"{project}: КРАСНАЯ — {red_reason(text) or 'см. лог'}\n"
        + (f"упали тесты: {', '.join(failed[:20])}\n" if failed else "")
        + f"полный лог: {last_build_log_path(project)} (читай read/grep диапазонами)\n\n{excerpt}"
    )


TOOLS = {
    "netbird": (
        {"wait": _NUM, "callback": _STR},
        [],
        "Корп-VPN NetBird (доступ к GitLab/Jira): статус; не подключён — сам запускает вход и возвращает "
        "SSO-ссылку — отдай её человеку дословно (он открывает, входит atom.team + 2ФА, сеть поднимается сама). "
        "wait=N — подождать подключения до N секунд (≤300) после того, как человек вошёл. "
        "callback — человек прислал адрес http://localhost:53000/?code=…&state=… (страница после входа, которая у "
        "него не открылась): передай его целиком, вход завершится на gmktec.",
        _netbird,
    ),
    "build_check": (
        {"path": _STR},
        ["path"],
        "Собрать и прогнать тесты системой репы (тот же verify, что гейт перед push) в клоне демона path "
        "(…/.orc/<репа>) с твоей правкой: зелёная или что упало + путь к полному логу. Долго (минуты) — "
        "только после правки, чтобы проверить её; ничего не коммитит. local_map_builder: ещё корпус как CI "
        "dataset_check (гейты) и A/B против текущего master (run_dataset --compare, в ответе) — так и снимай A/B; "
        "первый прогон на новом sha master дольше (разово собирает master).",
        _build_check,
    ),
    "orc_status": (
        {"ticket": _STR},
        [],
        "Что оркестратор знает и делает по задачам — из его ledger, фактами. С ticket (ADAS-N): план демона и "
        "шаги, MR и сколько смержено, ревью задачи (пробелы), выводы анализа (чего нет, противоречия), очередь "
        "work и последние действия демона по тикету. Без ticket: мои тикеты одной строкой каждый, вопросы, "
        "ждущие команды владельца (закрой / в ревью / прими уроки), последние сбои джоб. Отвечая на «что по "
        "задаче / что ждёт меня / что сделал демон», бери это, а не память.",
        lambda a: __import__("orchestrator.agents.mcp.orc_state", fromlist=["status"]).status(a.get("ticket") or ""),
    ),
    "orc_queue": (
        {},
        [],
        "Чем занят демон: задания work (идут и в очереди), джобы, которые идут сейчас, и последний прогон "
        "каждой джобы со статусом.",
        lambda a: __import__("orchestrator.agents.mcp.orc_state", fromlist=["queue"]).queue(),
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
