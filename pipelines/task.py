"""Задача по тикету — для `orc run task --ticket`; из чата и очереди задача идёт заданием task.run (work).

явные тикеты -> (на тикет, под локом сессии задачи: reader: план по репам
    -> на репу: dev -> пины, land_check, repair -> push, MR -> ответ в тикет) -> отчёт

Сценарий одной задачи и его правила — agents/task/one.py.
"""

from orchestrator.agents import task as T
from orchestrator.core import ForEach, registry

task = registry.pipeline(
    "task",
    [T.select_tickets, ForEach(T.task_one, on_error="collect"), T.report],
    "Задача по тикету: план, правки по репам, MR, ответ в тикет",
)
