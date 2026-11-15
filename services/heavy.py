"""Один тяжёлый процесс на машину: сборка verify (navigation — ~10 мин тестов), сборка стенда replay, прогон
replay. Параллельно они делили CPU, и прогоны replay браковались: DANode меряет свежесть сигналов по настенным
часам, на перегруженной машине DA выключался (15.11, первый заход A/B adcu!2830 — весь брак из-за сборки
navigation рядом). Слот — flock-файл в var/locks: его берут демон и инструменты (MCP orc-bags) в одном
контейнере; держатель записан в файл рядом — видно, кого ждём."""

from __future__ import annotations

import contextlib
import fcntl
import os
import time

LOCK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "var", "locks", "heavy.lock")


def holder() -> str:
    try:
        with open(LOCK + ".who", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


@contextlib.contextmanager
def slot(what: str, log=None, wait: bool = True):
    """Взять слот (ждать, пока освободится). wait=False и занят — yield False, работу не начинать."""
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    f = open(LOCK, "w")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if not wait:
                yield False
                return
            if log:
                log.info(f"тяжёлый слот занят ({holder() or '?'}) — {what} ждёт")
            t0 = time.time()
            fcntl.flock(f, fcntl.LOCK_EX)
            if log:
                log.info(f"тяжёлый слот: {what} дождался за {time.time() - t0:.0f} с")
        with open(LOCK + ".who", "w", encoding="utf-8") as w:
            w.write(f"{what} (pid {os.getpid()}, с {time.strftime('%H:%M:%S')})")
        yield True
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(f, fcntl.LOCK_UN)
        f.close()


def wrap(cmd: list[str]) -> list[str]:
    """Команда фонового процесса под слотом (сборка стенда — Popen в фоне): flock держит его до конца процесса."""
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    return ["flock", LOCK, *cmd]
