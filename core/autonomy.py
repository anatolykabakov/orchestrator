"""Рамки автономии — одна таблица «что демон делает сам» (docs/assistant_plan.md, «Структура», шаг 2).

Действие × чья просьба (owner — я, other — другие люди / событие без просьбы) → режим:
- auto — делает сам;
- notify — делает сам и пишет мне строку «что сделал»;
- ask — не делает: «❗ к тебе» (решаю я);
- off — не делает и не беспокоит.
Принцип — обратимость: читать, отвечать, push в ветку моего MR после сборки, перезапуск джоб — сам; ответ людям в их
треде — сам с отчётом; мерж, force-push, закрытие тикета, новые обязательства, чужие ветки — спрашивать.
Таблица по умолчанию — DEFAULTS; settings.yaml `autonomy.<действие>.<owner|other>` её переопределяет.
"""

from __future__ import annotations

MODES = ("auto", "notify", "ask", "off")

DEFAULTS: dict[str, dict[str, str]] = {
    "answer": {"owner": "auto", "other": "auto"},  # ответ фактами в тред / тикет
    "read": {"owner": "auto", "other": "auto"},  # работа на чтение: беги, CI, код → итог
    "fix_my_mr": {"owner": "auto", "other": "notify"},  # правка в моём MR (сборка, push)
    "task_my_ticket": {"owner": "auto", "other": "notify"},  # пайплайн task по моему тикету
    "new_ticket": {"owner": "auto", "other": "ask"},  # завести тикет на меня
    "retry_ci": {"owner": "auto", "other": "auto"},
    "self_steps": {
        "owner": "notify",
        "other": "notify",
    },  # демон сам берёт свои шаги «до закрытия» (+ строка мне)  # перезапуск джобы / пайплайна
    "pin_rollback": {"owner": "ask", "other": "ask"},
    "ride_pin": {
        "owner": "auto",
        "other": "ask",
    },  # пин пакета в накатную ветку adcu (только conanfile, граф conan)  # вернуть пин сабмодуля как в target
    "merge": {"owner": "ask", "other": "ask"},
    "force_push": {"owner": "ask", "other": "ask"},
    "close_ticket": {"owner": "ask", "other": "ask"},
}


def mode(ctx, action: str, owner: bool = True) -> str:
    """Режим действия; неизвестное действие — ask (не знаем — спрашиваем)."""
    who = "owner" if owner else "other"
    row = DEFAULTS.get(action, {"owner": "ask", "other": "ask"})
    val = (ctx.settings.get(f"autonomy.{action}.{who}") if ctx is not None else None) or row.get(who, "ask")
    val = str(val).lower()
    return val if val in MODES else "ask"


def does(ctx, action: str, owner: bool = True) -> bool:
    """Делает ли демон сам (auto / notify)."""
    return mode(ctx, action, owner) in ("auto", "notify")


def table(ctx) -> list[str]:
    """Таблица строками — для orc_status / документации."""
    return [f"{a}: я — {mode(ctx, a, True)}, другие — {mode(ctx, a, False)}" for a in DEFAULTS]
