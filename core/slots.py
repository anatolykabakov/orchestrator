"""Слоты модели: сколько ходов LLM идёт одновременно на весь процесс.

Джобы исполняются параллельно (core/runtime/loop), а у локального сервера qwen 2 слота и он медленный —
ходов модели не больше `loop.model_slots` (по умолчанию 1), сколько бы джоб ни работало.

Приоритет чата: ждущий ход чат-джобы (`loop.priority_jobs`) берёт освободившийся слот раньше
ждущих фоновых. Выбран приоритетный семафор, а не резервный слот: при model_slots=1 резервировать
нечего, а «чат вперёд очереди» работает при любом N и не простаивает слотами. Начатый фоновый ход
не прерывается — чат ждёт максимум один ход. Фоновые при непрерывном потоке чата могут ждать —
чат редкий, это приемлемо.

21.11: на сервере 2 слота, а чат ждал тяжёлые ходы (50-минутный разбор треда). `loop.model_slots: 2` и
`loop.model_slots_background: 1`: фоновым — не больше одного хода, второй слот — только приоритетным (чат,
gitlab-chat) — тяжёлые задачи идут по одной, чат отвечает без очереди.

Приоритет — свойство потока (джоба = поток, его ставит Scheduler): `with priority(True): ...`.
Вложенный ход в том же потоке (ask → run) слот повторно не берёт.
"""

from __future__ import annotations

import fcntl
import os
import threading
import time
from contextlib import contextmanager

# 28.11 (аудит): семафор живёт в памяти процесса — ручной `python3 -m orchestrator.cli run …` в том же контейнере
# слотов демона не видел, и на сервер с 2 слотами уходило 3+ хода (таймауты, оборванные ходы). Поверх семафора ход
# держит flock на одном из файлов model-slot-0..N-1 — общий счёт на все процессы; падение процесса снимает flock.
# Приоритет чата — по-прежнему внутри процесса.
LOCKDIR: str | None = None  # None — <репа>/var/locks (тесты подменяют)


def _lockdir() -> str:
    if LOCKDIR:
        return LOCKDIR
    from orchestrator import paths

    return os.path.join(paths.ROOT, "var", "locks")


def _file_slot(n: int):
    """Свободный файл слота (ждёт, пока освободится) → открытый файл с flock."""
    d = _lockdir()
    os.makedirs(d, exist_ok=True)
    while True:
        for i in range(n):
            f = open(os.path.join(d, f"model-slot-{i}.lock"), "w")
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return f
            except OSError:
                f.close()
        time.sleep(0.5)


_tls = threading.local()


def is_priority() -> bool:
    return bool(getattr(_tls, "priority", False))


@contextmanager
def priority(high: bool = True):
    """Ходы модели в этом потоке — приоритетные (чат)."""
    old = getattr(_tls, "priority", False)
    _tls.priority = bool(high)
    try:
        yield
    finally:
        _tls.priority = old


class ModelSlots:
    """Семафор на N ходов с приоритетом: фоновый ждёт, пока есть ждущий приоритетный."""

    def __init__(self, n: int = 1, background: int | None = None):
        self._cv = threading.Condition()
        self._n = max(1, int(n or 1))
        self._bg_cap = self._n if background is None else max(1, min(self._n, int(background)))
        self._busy = 0
        self._bg_busy = 0
        self._high_wait = 0
        self._held = threading.local()  # глубина в потоке — вложенный ход слот не берёт

    @property
    def size(self) -> int:
        return self._n

    def configure(self, n, background=None) -> None:
        with self._cv:
            self._n = max(1, int(n or 1))
            self._bg_cap = self._n if background is None else max(1, min(self._n, int(background)))
            self._cv.notify_all()

    def acquire(self, high: bool | None = None) -> None:
        depth = getattr(self._held, "depth", 0)
        if depth:
            self._held.depth = depth + 1
            return
        high = is_priority() if high is None else high
        with self._cv:
            if high:
                self._high_wait += 1
            try:
                while self._busy >= self._n or (not high and (self._high_wait or self._bg_busy >= self._bg_cap)):
                    self._cv.wait()
            finally:
                if high:
                    self._high_wait -= 1
                    self._cv.notify_all()  # фоновые ждали этого приоритетного — пусть перепроверят
            self._busy += 1
            if not high:
                self._bg_busy += 1
        try:
            self._held.file = _file_slot(self._n)
        except BaseException:
            self._held.depth, self._held.high = 1, high
            self.release()
            raise
        self._held.depth = 1
        self._held.high = high

    def release(self) -> None:
        self._held.depth -= 1
        if self._held.depth:
            return
        f = getattr(self._held, "file", None)
        if f is not None:
            self._held.file = None
            try:
                fcntl.flock(f, fcntl.LOCK_UN)
            finally:
                f.close()
        with self._cv:
            self._busy -= 1
            if not getattr(self._held, "high", False):
                self._bg_busy -= 1
            self._cv.notify_all()

    @contextmanager
    def turn(self, high: bool | None = None):
        self.acquire(high)
        try:
            yield
        finally:
            self.release()


MODEL = ModelSlots(1)  # общий на процесс; размер — bootstrap из settings loop.model_slots


def model_turn():
    """`with model_turn(): subprocess.run(<ход модели>)` — держать ТОЛЬКО на время хода."""
    return MODEL.turn()


def configure(n, background=None) -> None:
    MODEL.configure(n, background)


# --- лок цепочки ходов одной сессии -----------------------------------------------------------------
# Слот модели берётся на ОДИН ход, а юзкейс — цепочка ходов в одной сессии задачи (триаж → правка →
# описание; план → реализация; слияние → ремонт). Без лока между ходами цепочки в ту же сессию вклинивался
# ход другой джобы (ревью задачи, чат в MR) — и следующий ход цепочки видел чужой контекст. Лок — по ключу
# сессии (opencode.session.<тикет|mr>), на процесс; в своём потоке реентерабелен. Поток, уже держащий
# цепочку ДРУГОЙ сессии, не ждёт (вложенная цепочка) — так нет взаимной блокировки A→B / B→A.
_chains: dict[str, threading.RLock] = {}
_chains_mu = threading.Lock()


@contextmanager
def session_chain(key: str, lock_dir: str = ""):
    """Лок цепочки ходов сессии `key`. lock_dir — ещё и межпроцессный (flock на <lock_dir>/session-<ключ>.lock):
    ручной `cli run` другой джобы в той же сессии ждёт цепочку демона. Без lock_dir — только в процессе."""
    if not key:
        yield
        return
    held = getattr(_tls, "chains", None)
    if held is None:
        held = _tls.chains = []
    if held and key not in held:  # уже в цепочке другой сессии — не блокируем (см. выше)
        yield
        return
    with _chains_mu:
        lock = _chains.setdefault(key, threading.RLock())
    with lock:
        outer = key not in held
        fd = None
        if outer and lock_dir:
            import fcntl
            import os
            import re as _re

            os.makedirs(lock_dir, exist_ok=True)
            name = "session-" + _re.sub(r"[^\w.-]+", "_", key.removeprefix("opencode.session.")) + ".lock"
            fd = os.open(os.path.join(lock_dir, name), os.O_RDWR | os.O_CREAT, 0o644)
            fcntl.flock(fd, fcntl.LOCK_EX)
        held.append(key)
        try:
            yield
        finally:
            held.pop()
            if fd is not None:
                import os

                os.close(fd)  # закрытие снимает flock


def session_busy(key: str, lock_dir: str = "") -> bool:
    """Цепочка сессии `key` сейчас идёт (в этом процессе или в другом — по flock), не ждём. Чат ходит в форк
    занятой сессии: видит её историю, не вклинивается в цепочку задачи (та может идти часами)."""
    if not key or key in (getattr(_tls, "chains", None) or []):
        return False
    with _chains_mu:
        lock = _chains.get(key)
    if lock is not None:
        if not lock.acquire(blocking=False):
            return True
        lock.release()
    if lock_dir:
        import fcntl
        import os
        import re as _re

        path = os.path.join(
            lock_dir, "session-" + _re.sub(r"[^\w.-]+", "_", key.removeprefix("opencode.session.")) + ".lock"
        )
        if not os.path.exists(path):
            return False
        fd = os.open(path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        finally:
            os.close(fd)  # закрытие снимает flock
    return False
