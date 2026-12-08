"""Отчёты — выключенные джобы.

    digest:        MR, тикеты, непрочитанное -> рассказ -> сообщение мне
    interventions: мои ручные вмешательства за неделю -> кандидаты в сценарии
"""
from orchestrator.agents.reports import digest as D
from orchestrator.agents.reports import interventions as IV
from orchestrator.core import Produce, registry

digest = registry.pipeline("digest", [Produce(D.collect), D.narrate, D.render], "Дайджест статуса")
interventions = registry.pipeline("interventions", [IV.collect, IV.review], "Мои ручные вмешательства за неделю")
