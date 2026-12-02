"""Здоровье нод по требованиям на заездах (21.11 — LMB; 23.11 — общая схема: ядро + профили нод).

core.py — общее (выбор бегов, годность, оценка требований, отчёт, состояние); <нода>.py — профиль ноды
(требования, топики, декодер, метрики, снимки окон); config/node_health/<нода>.json — критерии оркестратора.
Архитектура и как добавить ноду/функцию — docs/node_health.md.
"""

from orchestrator.core import ForEach, Produce, registry
from orchestrator.agents.care.node_health import (
    fn,
    lmb,
)  # noqa: F401 — регистрация профилей (LMB; функции из config/node_health/fn_*.json)
from orchestrator.agents.care.node_health.core import (  # noqa: F401 — публичное API (тесты, бэклог)
    BUILD,
    NODES,
    Node,
    _episodes,
    _span_s,
    _windows,
    evaluate,
    node,
    one,
    report,
    select,
)
from orchestrator.agents.care.node_health.lmb import PARITY, measure  # noqa: F401 — совместимость (тесты LMB)

node_health = registry.pipeline(
    "node_health", [Produce(lambda ctx: None), select, ForEach(one, on_error="collect"), report]
)
