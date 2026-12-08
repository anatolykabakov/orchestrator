"""Ревью чужих MR, где я ревьюер: одно настоящее ревью, дальше сопровождение и апрув.

    очередь (wake / полный обход 180 мин)
      -> (на MR: новый head — reader: ревью в чекауте -> фильтр (critical + ≤3 nit, к строкам диффа, без дублей)
            -> комментарии · уже ревьюили — судьба моих тредов: resolved / clarified / withdraw / reply / handoff / wait
            -> апрув, если условия сошлись) -> отчёт

- без изменений и новых реплик в моих тредах модель не зовём — только проверка апрува;
- лимит ходов модели — внутри review_one (бюджет queue.take_turn), а не Limit перед ним.
"""

from orchestrator.agents.care.mr.review import one, queue, report
from orchestrator.core import ForEach, registry

mr_review = registry.pipeline(
    "mr_review",
    [queue.select_queue, ForEach(one.review_one, on_error="collect"), report.report],
    "Ревью MR, где я ревьюер: замечания, сопровождение тредов, апрув",
)
