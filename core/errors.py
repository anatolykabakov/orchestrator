"""Таксономия ошибок (план §2, §14-Фаза0).

Retry ретраит ТОЛЬКО Transient. SkipItem — «нечего делать» (не ошибка):
в ForEach пропускает элемент, пайплайн завершается skipped, не failed.
"""


class OrcError(Exception):
    """Базовая ошибка оркестратора."""


class Transient(OrcError):
    """Временный сбой (сеть/флейк CI) — безопасно ретраить."""


class Permanent(OrcError):
    """Постоянный сбой — ретрай бессмыслен, падаем сразу."""


class SkipItem(OrcError):
    """«Нечего делать» для этого элемента — не ошибка, а пропуск."""


class Paused(OrcError):
    """Сработал kill-switch (файл PAUSE) — останавливаемся чисто."""


# В local_coder StepStop и был SkipItem — держим как алиас.
StepStop = SkipItem
