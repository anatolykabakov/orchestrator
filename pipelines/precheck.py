"""Предпроверка моих MR по памяти ревьюеров (lock, пин mr-N, удалённые ключи, гайдлайны AW) — выключена.

    мои MR -> cap 5 -> (на MR: проверки) -> отчёт
"""
from orchestrator.agents.care.mr import precheck as P
from orchestrator.core import ForEach, Limit, registry

precheck = registry.pipeline(
    "precheck", [P.select, Limit(5), ForEach(P.one, on_error="collect"), P.report], "Предпроверка моих MR"
)
