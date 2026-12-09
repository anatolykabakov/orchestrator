"""Факты для ответов в чате — одним вызовом инструмента (этап 1 плана docs/archive/plan-2026-11.md: A1, A2, A4, A5).

Модель понимает вопрос свободным языком и выбирает инструмент; инструмент — код: версии, «есть / нет»,
цепочка до машины. Раньше модель собирала такие ответы десятком вызовов (7–11 мин на «мои задачи») и
ошибалась в версиях бэгов (ADAS-54813).

Сборка (ref) — прошивка adcu_soc_sw: коммит, ветка, тег, пайплайн или джоба (номер или URL), бэг
(BAG_…: коммит из git_info на момент записи). Всё — через GitLab API, без локальных клонов.

Модули: `common` (пакеты, резолв сборки, пины lock), `build` (что в сборке: где фикс, накат, конфиг
сборки), `work` (мои MR и CI, инкремент наката, теги, ожидание ревью, гигиена Jira). Этот модуль — фасад
прежних имён.
"""

from __future__ import annotations

import importlib

_WHERE = {
    "ADCU": "common",
    "_PIN": "common",
    "_enc": "common",
    "_settings": "common",
    "packages": "common",
    "_ver": "common",
    "resolve": "common",
    "_raw": "common",
    "pins": "common",
    "_addon_sha": "common",
    "ADDON": "common",
    "build_contents": "build",
    "_contains": "build",
    "ride_with_fix": "build",
    "where_fix": "build",
    "_ride_branches": "build",
    "_nodes": "build",
    "config_at": "build",
    "config_diff": "build",
    "my_mrs": "work",
    "ci_jobs": "work",
    "cleanup": "work",
    "_ver_ref": "work",
    "increment": "work",
    "untagged_merges": "work",
    "review_waiting": "work",
    "jira_hygiene": "work",
}


def __getattr__(name: str):
    """Прежнее имя → модуль, где оно живёт теперь; поиск при каждом обращении, так что подмена в тестах
    (mock.patch на модуле, где имя используется) видна и через фасад."""
    mod = _WHERE.get(name)
    if mod is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(f"orchestrator.core.services.facts.{mod}"), name)


def __dir__():
    return sorted(set(globals()) | set(_WHERE))
