"""Один свой MR — первый нужный шаг доводки до мёржабл; после него ход по MR окончен (CI перезапустится на новом
head). Правила — в порядке проверки:

* только мои MR (явный --mr — и чужой); MR на паузе («пока не правьте» — agents/shared/hold) не трогаем;
* пустой MR (ветка = target) — ни ребейза, ни починки: пуш только гонял бы CI;
* указатели подмодулей — за MR подмодуля; откатанные ботом CI — вернуть; двигали люди — не трогаем;
* стоял на другом MR, тот влит squash-ем — свой дифф одним коммитом на target (agents/ci/restack);
* отстал от target — ребейз, только когда нужен: конфликт, красный CI (кроме «красное у всех»), need_rebase;
  пока шаг задачи ждёт сборку из этого MR — target не вливаем;
* ребейз: без конфликтов — GitLab API; lockfile — механически; код — merge, конфликты разрешает модель, затем
  lock, сборка, ремонт; не вышло — к человеку, на пару head — одна попытка за cooldown;
* бамп пинов — до разбора CI (красный часто лечится новой версией); не вышел — дальше по шагам;
* ручные джобы и перезапуски — не больше max_job_retries на head; перезапуск — по рамкам автономии;
* красный CI: lock-check → кнопка lock-update; та же джоба красная у других MR — сводка, ни кодера, ни перезапуска;
  инфра → retry пайплайна; код — одна попытка на head за cooldown и не больше двух на пайплайн;
* правка кодера, откатывающая сам MR, не пушится; посадка — work.land (сборка, push с lease).
Инфра и механический ребейз — 0 LLM; дорогой кодер — только на код-поломку. Всё наружу — через ctx.effect.
"""

from __future__ import annotations

from orchestrator.core.errors import SkipItem
from orchestrator.agents.ci.bump import do_bump, need_bump
from orchestrator.agents.ci.ci import do_ci, need_ci
from orchestrator.agents.ci.jobs import do_play, do_retry, need_play, need_retry
from orchestrator.agents.ci.rebase import do_rebase, rebase_needed
from orchestrator.agents.ci.restack import do_restack, need_restack
from orchestrator.agents.ci.submodules import do_subdrift, do_subfollow, need_subdrift, need_subfollow

# Шаги доводки по порядку: (имя, нужен(ctx, gl, mr) → данные или пусто, сделать(ctx, gl, mr, данные) → Outcome).
# Отбор MR (queue) и сценарий — по одной таблице: MR берём, если нужен хоть один шаг; делаем первый нужный.
# Запросы к GitLab между «нужен» и «сделать» не дублируются — кэш в GitlabLive (CACHE_TTL).
STEPS = (
    ("subfollow", need_subfollow, do_subfollow),
    ("subdrift", need_subdrift, do_subdrift),
    ("restack", need_restack, do_restack),  # база стека влита squash-ем — до ребейза: её коммиты ему мешают
    ("rebase", rebase_needed, do_rebase),
    ("bump", need_bump, do_bump),
    ("play", need_play, do_play),
    ("retry_job", need_retry, do_retry),
    ("ci", need_ci, do_ci),
)


def fix_pipeline_one(ctx, mr) -> dict:
    gl = ctx.services.gitlab
    if gl.is_empty(mr["id"]):
        raise SkipItem(f"{mr['id']}: в MR нет изменений — пропуск (закрыть или наполнить — человеку)")
    for name, need, do in STEPS:
        arg = need(ctx, gl, mr)
        if not arg:
            continue
        if name != "bump":
            return do(ctx, gl, mr, arg).result()
        try:  # бамп не вышел (не зафетчилось, lock не собрался) — MR не стопорим: дальше play/retry/ci
            return do(ctx, gl, mr, arg).result()
        except SkipItem as e:
            ctx.log.info(f"{mr['id']}: бамп не вышел ({e}) — следующий шаг")
    raise SkipItem(f"{mr['id']}: зелёный и свежий — делать нечего")
