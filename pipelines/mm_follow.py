"""Треды Mattermost по моей работе, где отвечал чат: новое без @ — не теряем.

отслеживаемые треды (давно не проверенные первыми; новые — найти, закрытые — снять)
  -> (на тред: новые сообщения -> в карточку работы / как упоминание / шум) -> отчёт
"""

from orchestrator.agents.follow import threads as follow
from orchestrator.core import ForEach, registry

mm_follow = registry.pipeline(
    "mm_follow",
    [follow.select, ForEach(follow.check, on_error="collect"), follow.report],
    "Треды MM по моей работе: новое без упоминания — в карточку или как упоминание",
)
