"""Служебные джобы: сеть, чистка, сессии, самопроверка.

    netcheck:        wt0, DNS и HTTPS GitLab/Jira -> только смена состояния в канал (раз в 5 мин)
    housekeeping:    трейсы > 14 дн., прогоны ok > 30 дн., ротация лога > 50 МБ (04:30)
    session_archive: сессии тикетов и MR -> закрытые и влитые — в архив, карточка остаётся (07:30)
    selfcheck:       тесты, чтение кадра бэга, версии пакетов -> ❗ в канал (выключена)
"""
from orchestrator.agents.infra import housekeeping as HK
from orchestrator.agents.infra import netcheck as NC
from orchestrator.agents.infra import selfcheck as SC
from orchestrator.agents.infra import session_archive as SA
from orchestrator.core import registry

netcheck = registry.pipeline("netcheck", [NC.run], "Корп-сеть NetBird: GitLab и Jira достижимы")
housekeeping = registry.pipeline("housekeeping", [HK.run], "Суточная чистка трейсов, прогонов и лога")
session_archive = registry.pipeline(
    "session_archive", [SA.select, SA.run], "Сессии влитых MR и закрытых тикетов — в архив"
)
selfcheck = registry.pipeline("selfcheck", [SC.run], "Окружение не сломалось молча")
