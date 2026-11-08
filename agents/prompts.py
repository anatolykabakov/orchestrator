"""Промпты — в config/prompts/<юзкейс>.md (как рунбуки в config/runbooks/): правятся без кода.

Один файл на юзкейс, ходы и их блоки — секциями: строка `<!-- prompt: имя -->` открывает секцию
(текст до первого маркера — шапка-комментарий файла). Код только подставляет данные:
    prompts.render("review.mr", runbook=..., diff=...)     # файл review.md, секция mr
В секции `{имя}` — данные (необязательный блок приходит готовым текстом или ""), `{p[файл.секция]}` —
вставка другой секции. Литеральные { } удвоены: {{ }}. Файлы читаются на каждом вызове — правка
промпта работает без перезапуска демона.
"""

from __future__ import annotations

import os
import re

from ..services.runbooks import join_runbooks

_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config", "prompts")
_MARK = re.compile(r"^<!-- prompt: ([\w.-]+) -->[ \t]*$", re.M)


def sections(usecase: str) -> dict[str, str]:
    """Секции файла юзкейса: {имя: текст}."""
    with open(os.path.join(_DIR, usecase + ".md"), encoding="utf-8") as f:
        parts = _MARK.split(f.read())
    return {parts[i]: parts[i + 1].strip("\n") for i in range(1, len(parts) - 1, 2)}


def text(name: str) -> str:
    """Секция «юзкейс.имя» как есть (без подстановок)."""
    usecase, _, sec = name.partition(".")
    try:
        return sections(usecase)[sec]
    except KeyError:
        raise KeyError(f"нет промпта {name}: секции {sec!r} в config/prompts/{usecase}.md") from None


class _Include(dict):
    def __missing__(self, name: str) -> str:
        return text(name)


def render(name: str, **data) -> str:
    """Шаблон хода с данными; {p[x]} внутри — вставка фрагмента x.md."""
    return text(name).format(p=_Include(), **data)


def block(s: str) -> str:
    """Необязательный блок промпта: непустой — с пустой строкой после, пустой — ничего."""
    return s.rstrip("\n") + "\n\n" if s and s.strip() else ""


def runbook(*parts: str) -> str:
    """Блок рунбуков (юзкейс + репо) с шапкой «ориентир, верь коду» или ""."""
    rb = join_runbooks(*parts)
    return block(text("session.runbook_head") + "\n" + rb) if rb else ""


def tools_note(sid: str) -> str:
    """Пометка про инструменты для хода, продолжающего сессию (sid непустой): Code Mode при резюме
    пишет модели «tools.orcgitlab.* no longer available» — ложь, MCP подключён (проверено на qwen)."""
    return block(render("session.tools_note")) if sid else ""
