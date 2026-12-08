"""Ревью-треды моих MR: ответить, поправить, отчитаться.

    wake / полный обход -> мои MR с открытыми тредами -> cap (остаток — снова в wake)
      -> (на MR, под локом сессии задачи:
            пауза? -> треды, ждущие меня -> чекаут -> reader: триаж (кэш сутки) -> рамки автономии
            -> fix: dev, ≤5 тредов -> посадка work.land -> описание MR
            -> ответы по тредам · fixes -> очередь work · human -> мне)
      -> отчёт

Порядок, на котором всё держится:
- лок сессии задачи — на весь MR: между триажем и правкой в ту же сессию не вклинится task.run; сессия занята —
  MR снова в wake, слот не держим;
- чекаут ветки — до триажа: reader читает код той ветки, которую потом правит dev;
- рамки автономии — после триажа и до правки: модель решает «что», код — «можно ли»;
- посадка — общая с задачами и fix-pipeline (work.land): пины, lock, стиль, сборка verify, repair, push с lease;
- «Поправил в sha» — только если правка в ветке и задевает файлы из треда; сбой среды — без ответа, повтор.

dry-run: триаж и правка идут, push и ответы — нет; правка — патчем в var/traces.
"""

from orchestrator.agents.inbox.gitlab import one, queue, report
from orchestrator.core import ForEach, Limit, registry

gitlab_comments = registry.pipeline(
    "gitlab_comments",
    [
        queue.select_my_mrs,  # wake.gitlab-comments или полный обход раз в 120 мин (event_jobs)
        Limit("review.max_mrs_per_run", 3, rest=queue.wake_rest),
        ForEach(one.gitlab_comments_one, on_error="collect"),
        report.report,
    ],
    "Ревью-треды моих MR: ответ, правка с проверкой сборкой, отчёт",
)
