"""Промпты — в config/prompts/*.md (как рунбуки в config/runbooks/): правятся без кода, видны в git.

Один ход модели = один шаблон `<юзкейс>.<ход>.md`, код только подставляет данные:
    prompts.render("review", runbook=..., diff=...)
В шаблоне `{имя}` — данные из кода (необязательный блок приходит готовым текстом или ""),
`{p[фрагмент]}` — вставка общего md (session.*, chat.sys). Литеральные { } в md удвоены: {{ }}.
Файлы читаются на каждом вызове — правка промпта работает без перезапуска демона.
"""

from __future__ import annotations

import os

from ..services.runbooks import join_runbooks

_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config", "prompts")


def text(name: str) -> str:
    """Фрагмент как есть (без подстановок)."""
    with open(os.path.join(_DIR, name + ".md"), encoding="utf-8") as f:
        return f.read().rstrip("\n")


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
    return block(text("runbook.head") + "\n" + rb) if rb else ""


def tools_note(sid: str) -> str:
    """Пометка про инструменты для хода, продолжающего сессию (sid непустой): Code Mode при резюме
    пишет модели «tools.orcgitlab.* no longer available» — ложь, MCP подключён (проверено на qwen)."""
    return block(render("session.tools_note")) if sid else ""
