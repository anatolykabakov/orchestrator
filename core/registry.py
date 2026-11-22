"""Реестр имя→агент/пайплайн (план §2).

@agent("name") на функции `(ctx, value)->value` или классе-Agent регистрирует его;
Pipeline(..., register=True) регистрирует пайплайн. CLI/Runner резолвят по имени.
"""

from __future__ import annotations

import importlib
import pkgutil
from typing import Callable

from .agent import Agent, FunctionAgent, Pipeline

_AGENTS: dict[str, Agent] = {}
_PIPELINES: dict[str, Pipeline] = {}


def agent(name: str) -> Callable:
    def deco(obj):
        if isinstance(obj, type) and issubclass(obj, Agent):
            inst = obj()
            inst.name = name
            _AGENTS[name] = inst
            return obj
        if isinstance(obj, Agent):
            obj.name = name
            _AGENTS[name] = obj
            return obj
        if callable(obj):
            _AGENTS[name] = FunctionAgent(obj, name=name)
            return obj
        raise TypeError(f"@agent применён к не-агенту: {obj!r}")

    return deco


def pipeline(name: str, steps, register: bool = True) -> Pipeline:
    p = Pipeline(name, steps)
    if register:
        _PIPELINES[name] = p
    return p


def get_agent(name: str) -> Agent:
    if name not in _AGENTS:
        raise KeyError(f"нет агента {name!r}; есть: {sorted(_AGENTS)}")
    return _AGENTS[name]


def resolve(name: str):
    """Пайплайн приоритетнее агента (для CLI run)."""
    if name in _PIPELINES:
        return _PIPELINES[name]
    return get_agent(name)


def list_agents() -> list[str]:
    return sorted(_AGENTS)


def list_pipelines() -> list[str]:
    return sorted(_PIPELINES)


def load_all(package: str = "orchestrator.agents"):
    """Импортировать все модули пакета рекурсивно — их декораторы сами регистрируются.
    22.11: обход был в один уровень, модули подпакетов регистрировались только через ручной список в их
    __init__.py — node_health туда не вписали, джоба node-health с 21.11 падала «нет агента 'node_health'»."""
    mod = importlib.import_module(package)
    for info in pkgutil.walk_packages(mod.__path__, prefix=f"{package}."):
        importlib.import_module(info.name)
