"""Реестр пайплайнов: имя → Pipeline.

Модуль агента при импорте регистрирует свой пайплайн (`registry.pipeline("gitlab_comments", [...])`); load_all
импортирует все модули agents/, планировщик находит пайплайн джобы по имени из config/jobs.yaml (resolve).
"""

from __future__ import annotations

import importlib
import pkgutil

from .agent import Pipeline

_PIPELINES: dict[str, Pipeline] = {}


def pipeline(name: str, steps, register: bool = True) -> Pipeline:
    p = Pipeline(name, steps)
    if register:
        _PIPELINES[name] = p
    return p


def resolve(name: str) -> Pipeline:
    if name not in _PIPELINES:
        raise KeyError(f"нет пайплайна {name!r}; есть: {sorted(_PIPELINES)}")
    return _PIPELINES[name]


def list_pipelines() -> list[str]:
    return sorted(_PIPELINES)


def load_all(package: str = "orchestrator.agents"):
    """Импортировать все модули пакета рекурсивно — их пайплайны сами регистрируются.
    22.11: обход был в один уровень, модули подпакетов регистрировались только через ручной список в их
    __init__.py — node_health туда не вписали, джоба node-health с 21.11 падала «нет агента 'node_health'»."""
    mod = importlib.import_module(package)
    for info in pkgutil.walk_packages(mod.__path__, prefix=f"{package}."):
        importlib.import_module(info.name)
