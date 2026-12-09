"""Возможности демона — одна запись на юзкейс: что умеет, в каких рамках, откуда запускается (docs/assistant_plan.md,
«Возможности»).

Возможность = имя (ключ действия в блоке actions ответа модели), строка автономии (core/autonomy), строка промпта
(config/prompts/actions.md), проверка без побочных эффектов (check → "" или причина отказа), исполнитель и входы, из
которых она доступна: mm — чат Mattermost, gl — @qwen в треде MR GitLab. Исполнитель от входа не зависит: отвечает
по адресу просьбы (agents/shared/status). Действие выполняет код после хода модели (повтор хода не дублирует push / тикет);
модель выбирает и пересказывает.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

MM, GL = "mm", "gl"


@dataclass
class Call:
    """Вызов возможности: аргумент (текст действия) и просьба, из которой он пришёл."""

    arg: str
    to: dict = field(default_factory=dict)  # адрес просьбы (agents/shared/status): куда отвечать
    owner: bool = True  # просьба моя (я) или нет (другие / инициатива демона)
    text: str = ""  # сообщение целиком
    query: str = ""  # просьба без триггера
    thread: str = ""  # беседа до просьбы — задаче по тикету (MM дочитает тред сам)
    tgt: dict = field(default_factory=dict)  # работа разговора: mr, ticket, skey, label
    new: str = ""  # ключ тикета, заведённого этим же блоком
    out: dict = field(default_factory=dict)  # итог блока (черновик тикета в dry)
    change: bool = False  # do: просьба меняет задачу (новые требования) — план заново, а не продолжение
    said: str = ""  # текст ответа хода — действие не дублирует то, что в нём уже сказано (27.11)
    takes_new: bool = False  # тем же блоком тикет берут в работу ({"do": "new"}) — просили правки, а не разбор


@dataclass
class Capability:
    """Строки промпта — не здесь: config/prompts/actions.md, секция <name>; нет секции — возможность не показывается
    модели отдельной строкой."""

    name: str
    autonomy: str
    run: Callable | None = None  # fn(ctx, Call) → dict
    check: Callable | None = None  # fn(ctx, Call) → "" | причина отказа (без побочных эффектов)
    inputs: tuple[str, ...] = (MM, GL)


_CAPS: dict[str, Capability] = {}


def register(cap: Capability) -> Capability:
    _CAPS[cap.name] = cap
    return cap


def load() -> None:
    """Модули, которые регистрируют возможности (импорт идемпотентен)."""
    from orchestrator.agents.chat import actions  # noqa: F401


def get(name: str) -> Capability | None:
    load()
    return _CAPS.get(name)


def names(where: str) -> tuple[str, ...]:
    """Возможности входа `where` в порядке регистрации (порядок = порядок строк в промпте)."""
    load()
    return tuple(n for n, s in _CAPS.items() if s.run and where in s.inputs)


def _prompt(section: str) -> str:
    from orchestrator.agents.shared import prompts

    try:
        return prompts.render(f"actions.{section}")
    except KeyError:
        return ""


def hints(where: str = "mm") -> str:
    """Строки действий для промпта чата — из config/prompts/actions.md, в порядке регистрации."""
    load()
    return "\n".join(t for t in (_prompt(n) for n in names(where)) if t)


def can(ctx, name: str, call: Call, where: str = "mm") -> tuple[str, str]:
    """Пройдёт ли действие → (режим, причина): режим auto / notify — сделает; ask / off — нет (причина — рамки);
    "no" — проверка не прошла (причина — почему)."""
    from orchestrator.core import autonomy

    s = get(name)
    if not s or not s.run or where not in s.inputs:
        return "no", f"возможности «{name}» нет" + (f" для входа {where}" if s else "")
    mode = autonomy.mode(ctx, s.autonomy, owner=call.owner)
    if mode in ("ask", "off"):
        return mode, f"по рамкам автономии ({s.autonomy}) это решаешь ты"
    why = s.check(ctx, call) if s.check else ""
    return ("no", why) if why else (mode, "")


def run(ctx, name: str, call: Call) -> dict:
    """Исполнить возможность (рамки — у вызывающего: can)."""
    return get(name).run(ctx, call)


def table(ctx) -> list[str]:
    """«Что умею и в каких рамках» — для orc_status."""
    from orchestrator.core import autonomy

    load()
    out = []
    for s in _CAPS.values():
        if not s.run:
            continue
        where = "/".join(s.inputs)
        out.append(
            f"{s.name} ({where}): я — {autonomy.mode(ctx, s.autonomy, True)}, "
            f"другие — {autonomy.mode(ctx, s.autonomy, False)}"
        )
    return out
