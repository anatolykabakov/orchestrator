"""Посадка отложенного шага задачи: сборка пакета вышла — патч, перепин, сборка, push.

    сеть есть? -> опрос своих пунктов «сборка» (раз в 2 мин на задачу; все дождались — задание task.land)
      -> взять task.land -> (на задание: task_one land_only: патч -> перепин -> сборка -> push/MR) -> отчёт

Отдельная полоса, не work: посадка по дождавшейся сборке не стоит за часовой задачей (04.12 ADAS-52487).
Модель — только если сборка красная (ход «почини»); по патчу нельзя — полное продолжение в work.
"""

from orchestrator.agents.task import land_job as task_land
from orchestrator.agents.work import queue
from orchestrator.core import ForEach, registry

land = registry.pipeline(
    "land",
    [task_land.take, ForEach(queue.run_one, on_error="collect"), task_land.report],
    "Посадка отложенного шага задачи по патчу, когда вышла сборка пакета",
)
