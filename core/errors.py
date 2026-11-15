"""Таксономия ошибок (план §2, §14-Фаза0).

SkipItem — «нечего делать» (не ошибка): в ForEach пропускает элемент, пайплайн завершается skipped, не failed.
Остальное — обычные исключения: громкая ошибка прогона (runner). Transient/Permanent/Paused и Retry удалены
15.11 — их никто не бросал (план, архитектура d).
"""


class OrcError(Exception):
    """Базовая ошибка оркестратора."""


class SkipItem(OrcError):
    """«Нечего делать» для этого элемента — не ошибка, а пропуск."""


# В local_coder StepStop и был SkipItem — держим как алиас.
StepStop = SkipItem
