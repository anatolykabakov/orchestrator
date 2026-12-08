"""Здоровье нод по требованиям на заездах — выключена.

    ноды (node_health.nodes) -> (на ноду: требования против записи) -> отчёт в канал
"""
from orchestrator.agents.care import node_health as NH
from orchestrator.core import ForEach, registry

node_health = registry.pipeline(
    "node_health", [NH.select, ForEach(NH.one, on_error="collect"), NH.report], "Здоровье нод на заездах"
)
