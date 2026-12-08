"""Наблюдение: watch видит изменения, events решает, кого разбудить.

    watch:  мои открытые MR и тикеты (GitLab, Jira) -> сравнение со снимком -> события в ledger
    events: необработанные события -> обработчики (care/events/handlers, @events.on)

watch — единственный регулярный опрос всех моих MR и тикетов (раз в 10 мин: до 21.11 каждая джоба грузила их
сама — GitLab отвечал 429). events — дешёвый (раз в 1 мин): mr.head / note / pipeline / merge_status / review —
wake.<джоба> с ключом MR; mr.merged, mr.bump — продолжение ждавших задач; ticket.* — шаги «до закрытия».
События пишет не только watch (bump_deps — mr.bump). Первый снимок событий не даёт — без лавины после рестарта.
"""

from orchestrator.agents.care.events import watch as W
from orchestrator.core import registry

watch = registry.pipeline("watch", [W.poll], "Опрос моих MR и тикетов: изменения — в события")
events = registry.pipeline("events", [W.dispatch], "Диспетчер событий: разбудить джобы, продолжить задачи")
