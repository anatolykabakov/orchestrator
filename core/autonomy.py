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
    # ответ фактами в тред / тикет
    "answer": {"owner": "auto", "other": "auto"},
    # работа на чтение: беги, CI, код → итог
    "read": {"owner": "auto", "other": "auto"},
    # правка в моём MR (сборка, push)
    "fix_my_mr": {"owner": "auto", "other": "notify"},
    "restore_file": {"owner": "auto", "other": "ask"},  # вернуть файл MR к target (lock — тоже): только по моей команде
    # пауза на мой MR / снять её (gitlab-comments и fix-pipeline его пропускают) — только по моей просьбе
    "mr_hold": {"owner": "auto", "other": "ask"},
    # пайплайн task по моему тикету
    "task_my_ticket": {"owner": "auto", "other": "notify"},
    # завести тикет на меня
    "new_ticket": {"owner": "auto", "other": "ask"},
    # перезапуск джобы / пайплайна
    "retry_ci": {"owner": "auto", "other": "auto"},
    # демон сам берёт свои шаги «до закрытия» (+ строка мне)
    "self_steps": {"owner": "notify", "other": "notify"},
    # вернуть пин сабмодуля как в target
    "pin_rollback": {"owner": "ask", "other": "ask"},
    # пин пакета в накатную ветку adcu (только conanfile, граф conan)
    "ride_pin": {"owner": "auto", "other": "ask"},
    # влить master в накатную ветку adcu (пины ветки сохраняются, конфликт в коде — к людям)
    "ride_update": {"owner": "auto", "other": "ask"},
    # влить мой MR adcu в ветку накатного бота (сборка, тесты, «чужое не тронуто» — до push)
    "ride_merge": {"owner": "auto", "other": "ask"},
    # демон сам докидывает в накатку работу, помеченную «катать», на пост бота (+ строка мне)
    "ride_auto": {"owner": "notify", "other": "notify"},
    "merge": {"owner": "ask", "other": "ask"},
    "force_push": {"owner": "ask", "other": "ask"},
    # мой тикет: все MR смержены, ревью задачи чистое на этом наборе MR, гейты AW закрыты — закрываю сам и пишу
    # строку (21.11: «автоматически закрывать, если MR смержены»); чужой — только спрашиваю
    "close_ticket": {"owner": "notify", "other": "ask"},
    # переименовать мой MR по просьбе в треде (09.12: просили не раз — демон отдавал мне)
    "mr_title": {"owner": "auto", "other": "notify"},
    # поправить фрагмент описания моего тикета по просьбе в треде (09.12, tsr!82: Дмитрий просил поправить фразу
    # в ADAS-52487 — демон умел только читать); чужой тикет — не трогаем (проверка кодом в ticket_desc)
    "ticket_edit": {"owner": "auto", "other": "notify"},
    # статус моего тикета (In Review) по моей просьбе в чате — обратимо
    "ticket_status": {"owner": "auto", "other": "ask"},
    # принять/отклонить предложенные уроки задачи (коммит в SKILL.md) — только по моей просьбе
    "lessons": {"owner": "auto", "other": "ask"},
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
