"""Реестр пайплайнов: имя → Pipeline.

Пайплайны объявлены в pipelines/ — по модулю-оглавлению на джобу (`registry.pipeline("chat", [...], "что делает")`);
шаги — в agents/. load_all импортирует agents/ (обработчики очереди и событий, возможности чата регистрируются
при импорте) и pipelines/; планировщик находит пайплайн джобы по имени из config/jobs.yaml (resolve).
"""

from __future__ import annotations

import importlib
import pkgutil

from orchestrator.core.agent import Pipeline

_PIPELINES: dict[str, Pipeline] = {}


def pipeline(name: str, steps, description: str = "", register: bool = True) -> Pipeline:
    p = Pipeline(name, steps, description)
    if register:
        _PIPELINES[name] = p
    return p


def resolve(name: str) -> Pipeline:
    if name not in _PIPELINES:
        raise KeyError(f"нет пайплайна {name!r}; есть: {sorted(_PIPELINES)}")
    return _PIPELINES[name]


def list_pipelines() -> list[str]:
    return sorted(_PIPELINES)


def load_all(packages=("orchestrator.agents", "orchestrator.pipelines")):
    """Импортировать все модули пакетов рекурсивно — пайплайны, обработчики и возможности сами регистрируются.
    22.11: обход был в один уровень, модули подпакетов регистрировались только через ручной список в их
    __init__.py — node_health туда не вписали, джоба node-health с 21.11 падала «нет агента 'node_health'»."""
    for package in (packages,) if isinstance(packages, str) else packages:
        mod = importlib.import_module(package)
        for info in pkgutil.walk_packages(mod.__path__, prefix=f"{package}."):
            importlib.import_module(info.name)
