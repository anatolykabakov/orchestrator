"""Открытые пункты работы — чтобы задача не висла молча (docs/assistant_plan.md, «Открытые пункты»).

Аудит 17.11: ~120 «❗ к тебе» за неделю ушли строкой в канал и больше не отслеживались; шаги «демон» в «до закрытия»
никто не запускал; ожидания других — без возраста; Need Info — «ответить (я)» по статусу, хотя в комментарии был план.
Теперь у единицы работы (services/units, поле open) — список пунктов:
{id, kind, ref, what, owner: я|демон|другие, who, src, link, since, closed_at, note, nudged, tries, task, blocks}.

Откуда: каждое «❗ к тебе» (Context.report → capture), шаги «до закрытия» (close_plan → sync_steps), пререквизиты задачи
(needs плана, комментарии, команды @qwen wait — from_needs). Как закрывается (джоба open-items, раз в 30 мин; мерж и
бамп пина — сразу событиями care/watch) — по kind:
- merge / release / review / approval / ride / answer / package / manual — пререквизиты (ждём других);
- build — сборка пакета MR задачи опубликована (или вышел stable): шаг с пином на него ждал (care/dep_pin);
- thread — тред GitLab решён или в нём ответил я / ассистент; mr_ci — CI MR не красный или MR закрыт;
- mr_head — в MR новый коммит; review_gap / analysis — ревью задачи / выводы анализа стали полными;
- ticket_done — тикет закрыт; job_green — джоба больше не падает у других; jira_reply — ответ в тикете после
  комментария; mention — я написал в треде после упоминания; step — шаг исчез из «до закрытия»;
- без проверки (note) — истекает через open_items.expire_days.
Реакции: демон — сам ставит в работу (task.resume, рамки autonomy.self_steps; ≤ 2 попыток, потом — мне);
другие — «дождались» → продолжение задачи (blocks), висит prereqs.nudge_days — напоминание; я — напоминание через
nudge_days, дальше раз в неделю. Видно: дайджест «⏳ ВИСИТ», orc_status, «@qwen что висит».
"""

# API пунктов для остального демона (задача, чаты, события, дайджест): хранение и вид — без знания о джобе
from orchestrator.agents.care.tickets.open_items.store import (  # noqa: F401
    DAEMON,
    INBOX,
    ME,
    OTHERS,
    PREREQ,
    RESUME_KIND,
    TASK_KINDS,
    UNMERGED,
    add,
    capture,
    close,
    from_needs,
    items,
    open_list,
    sync_steps,
)
from orchestrator.agents.care.tickets.open_items.views import hanging, lines, steps  # noqa: F401
from orchestrator.agents.care.tickets.open_items.checks import check_one  # noqa: F401
from orchestrator.agents.care.tickets.open_items.react import maybe_resume  # noqa: F401
