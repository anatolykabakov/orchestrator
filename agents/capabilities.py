"""Возможности демона — одна запись на юзкейс: что умеет, в каких рамках, откуда запускается (docs/assistant_plan.md,
«Возможности»).

Возможность = имя (ключ действия в чате), строка автономии (core/autonomy), строка-подсказка для промпта, проверка без
побочных эффектов (check → "" или причина отказа) и исполнители по входам:
- mm — просьба в Mattermost (@qwen, упоминание, DM): ответ в тред;
- gl — просьба в треде MR GitLab: ответ в тред MR;
- step — шаг «до закрытия» демона (close_plan / open_items): итог — строкой мне.
Из реестра получаются ключи блока действий и строки промпта чата, проверка can_do (MCP) и шаги демона, поэтому
новый юзкейс — одна запись (раньше: ACTION_KEYS, карта автономии, обработчик, строка chat.md по отдельности).
Действие выполняет код после хода модели (повтор хода не дублирует push / тикет); модель выбирает и пересказывает.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable


@dataclass
class Call:
    """Вызов возможности: аргумент (текст действия) + откуда пришло. Поля входа — у своего исполнителя."""

    arg: str
    owner: bool = True  # просьба моя (я) или нет (другие / инициатива демона)
    msg: dict | None = None  # mm: сообщение Mattermost
    tgt: dict = field(default_factory=dict)  # mm: сессия разговора (mr, ticket, skey)
    query: str = ""  # mm: текст просьбы
    new: str = ""  # mm: ключ тикета, заведённого этим же блоком
    out: dict = field(default_factory=dict)  # mm: итог блока (черновик тикета в dry)
    mr: dict | None = None  # gl: MR треда
    item: dict | None = None  # gl: тред MR
    skey: str = ""
    ticket: str = ""
    unit: str = ""  # step: единица работы шага


@dataclass
class Capability:
    """Строки промпта — не здесь: config/prompts/actions.md, секция <name> (действие чата) и step_<name> (шаг «до
    закрытия»); нет секции — возможность не показывается модели на этом входе."""

    name: str
    autonomy: str
    runners: dict[str, Callable] = field(default_factory=dict)  # вход → fn(ctx, Call) → dict
    check: Callable | None = None  # fn(ctx, Call) → "" | причина отказа (без побочных эффектов)


_CAPS: dict[str, Capability] = {}


def register(cap: Capability) -> Capability:
    _CAPS[cap.name] = cap
    return cap


def load() -> None:
    """Модули, которые регистрируют возможности (импорт идемпотентен)."""
    from .inbox import mm, ride_pin  # noqa: F401


def get(name: str) -> Capability | None:
    load()
    return _CAPS.get(name)


def names(where: str) -> tuple[str, ...]:
    """Возможности входа `where` в порядке регистрации (порядок = порядок строк в промпте)."""
    load()
    return tuple(n for n, s in _CAPS.items() if where in s.runners)


def _prompt(section: str) -> str:
    from . import prompts

    try:
        return prompts.render(f"actions.{section}")
    except KeyError:
        return ""


def hints(where: str = "mm") -> str:
    """Строки действий для промпта чата — из config/prompts/actions.md, в порядке регистрации."""
    load()
    return "\n".join(t for t in (_prompt(n) for n, s in _CAPS.items() if where in s.runners) if t)


def step_hints() -> str:
    """Возможности для шагов «до закрытия» (close_plan): секции step_<имя>."""
    load()
    return "\n".join(
        f"- {n}: {t}" for n, s in _CAPS.items() if "step" in s.runners for t in [_prompt(f"step_{n}")] if t
    )


def can(ctx, name: str, call: Call, where: str = "mm") -> tuple[str, str]:
    """Пройдёт ли действие → (режим, причина): режим auto / notify — сделает; ask / off — нет (причина — рамки);
    "no" — проверка не прошла (причина — почему)."""
    from ..core import autonomy

    s = get(name)
    if not s or where not in s.runners:
        return "no", f"возможности «{name}» нет" + (f" для входа {where}" if s else "")
    mode = autonomy.mode(ctx, s.autonomy, owner=call.owner)
    if mode in ("ask", "off"):
        return mode, f"по рамкам автономии ({s.autonomy}) это решаешь ты"
    why = s.check(ctx, call) if s.check else ""
    return ("no", why) if why else (mode, "")


def run(ctx, name: str, call: Call, where: str = "mm") -> dict:
    """Исполнить возможность на входе `where` (рамки — у вызывающего: can)."""
    return get(name).runners[where](ctx, call)


def table(ctx) -> list[str]:
    """«Что умею и в каких рамках» — для orc_status."""
    from ..core import autonomy

    load()
    out = []
    for s in _CAPS.values():
        if not s.runners:
            continue
        where = "/".join(s.runners)
        out.append(
            f"{s.name} ({where}): я — {autonomy.mode(ctx, s.autonomy, True)}, "
            f"другие — {autonomy.mode(ctx, s.autonomy, False)}"
        )
    return out
