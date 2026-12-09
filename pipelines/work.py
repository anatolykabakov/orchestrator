"""Очередь фоновой работы: задание и условие, чего оно ждёт.

    сеть есть? -> взять N заданий (ledger: work) -> (на задание: обработчик по виду) -> отчёт

Виды: task.run / task.resume (задача), act.work (правка в MR из треда, чата, Jira), ride.merge (накат), read
(работа на чтение), ride.combine …
- Later из обработчика — задание отложено без счёта попытки, ждёт до своего горизонта (сборка head — 3 ч,
  пост наката — 72 ч), дальше обычный сбой;
- сбой — повтор, после shared.inbox.work_attempts — failed и «❗ к тебе»; итог — по адресу просьбы (agents/shared/status);
- без приоритета на слот модели: ответы чата идут вперёд.
"""

from orchestrator.agents.work import queue
from orchestrator.core import ForEach, registry

work = registry.pipeline(
    "work",
    [queue.take, ForEach(queue.run_one, on_error="collect"), queue.report],
    "Очередь заданий: задачи, правки в MR, накат, работа на чтение",
)
