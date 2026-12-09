"""task — задача из Jira → план → решение по плану → ответ в тикет (и MR, если это правка).

Два хода ОДНОЙ сессии задачи (ledger opencode.session.<тикет>; дальше по ней же идут ревью и CI):
1. ПЛАН (orc-reader: read/grep, git на чтение, MCP gitlab/jira/bags, рунбуки) — вся подготовка:
   type (analysis/bugfix/feature), deliverable, context (опорные факты, проверенные по источнику:
   сборки бэгов, версии, окна, path:line), steps [{do, done_when, repo/title/test для правки}], needs.
   Граница: «что, где и с чем сравнивать» — здесь; метрики и выводы — во втором ходе.
   Начать нельзя — steps пустой, jira_comment о том, чего не хватает.
2. РЕШЕНИЕ по плану:
   - analysis → solve (orc-reader): {steps: [{n, result, evidence}], verdict, jira_comment}. Шаги без
     result/evidence — реплика «доделай» той же сессией (task.max_nudges, по умолчанию 1); не закрылось —
     в ответ строкой «Не сделано».
   - bugfix/feature → implement (orc-dev) — ОДИН ход на все шаги с репой: чекауты готовы до хода →
     {addressed, skipped, jira_comment}; приземление — по каждой репе отдельно.

Страховка — в оркестраторе: ветка — MR задачи в репе (если есть) или новая orc/<тикет>; pre-commit
(стиль, не блокирует) → сборка+тесты (без зелёной нет пуша) → коммит, push, MR. Ответ в тикет —
jira_comment + ссылки на MR. dry (--dry-live): правка — патчем в traces, чекаут откатывается,
комментарий и MR — в лог/traces, наружу ничего, сессия в ledger не пишется.

Модули — по стадиям, в порядке потока (сценарий — one.run_one_task):
  ticket   — чтение задачи: тикет, подпись (изменилась ли), просьба и тред из чата, «В работу»;
  plan     — ход плана и продолжение прошлого (continuation), решение анализа (solve_turn);
  checkout — ветка шага: MR задачи / новая orc/<тикет> / поверх открытого MR, патч прошлого прогона;
  change   — ОДИН ход dev на все шаги, пересечение с моими MR, посадка по репе;
  land     — посадка одной репы: пины → lock → стиль → сборка → гейт AW → repair → push + MR;
  sub_bump — MR в adcu со сдвигом сабмодуля аддона;
  finish   — ответ по фактам приземления, комментарий в тикет, строка мне, сессия;
  render   — тексты для людей (план, тело MR, комментарий в тикет);
  one      — сценарий одной задачи и его правила.

Джобы вокруг задачи (свои пайплайны, тот же домен):
  land_job        — task_land: довести MR задачи до слияния;
  review          — task_review: ревью задачи (режим анализа — analysis_review);
  wait            — task_wait: чего ждём от людей, продолжение задачи;
  lessons         — уроки из ревью и сессий."""

from __future__ import annotations

import subprocess  # noqa: F401 — тесты подменяют subprocess.run гейта AW через фасад

from orchestrator.core.services.vcs.repo import dry_patch, land_check, save_patch, stage_all  # noqa: F401
from orchestrator.core.services.vcs.repo import ensure_repo, fresh_worktree  # noqa: F401
from orchestrator.core.services.vcs.repo import git_out as _git  # noqa: F401
from orchestrator.core.services.vcs.repo import red_excerpt  # noqa: F401 — разбор лога сборки (общий с MCP)
from orchestrator.core.services.bags.passports import compact_passports  # noqa: F401
from orchestrator.core.services.bags.passports import passports as _bag_passports  # noqa: F401
from orchestrator.core.services.bags.passports import prefetch as _prefetch_bags  # noqa: F401
from orchestrator.agents.shared import prompts  # noqa: F401
from orchestrator.agents.shared.session import (
    READER,
    lockdir,
    repo_dir,
    save_session,
    session_key,
    task_session,
    tracedir,
    workspace,
)  # noqa: F401

# фасад пакета: соседи (inbox, care) и тесты берут имена отсюда
from orchestrator.agents.task.render import step_labels, plan_text, mr_body, jira_comment  # noqa: F401
from orchestrator.agents.task.plan import (  # noqa: F401
    _comments,
    _runbook_index,
    _stale_blocks,
    continuation,
    landable,
    open_mrs_block,
    plan_turn,
    remember_plan,
    solve_turn,
    still_blocked,
    turn,
)
from orchestrator.agents.task.ticket import _task_sig, _ticket, read_task, select_tickets, start_ticket  # noqa: F401
from orchestrator.agents.task.checkout import (
    _checkout,
    apply_saved,
    discard_worktree,
    repo_style,
    stack_base,
)  # noqa: F401
from orchestrator.agents.task.change import implement, overlaps  # noqa: F401
from orchestrator.agents.task.land import aw_gate_local, infra, land_repo  # noqa: F401
from orchestrator.agents.task.sub_bump import sub_bump_mr  # noqa: F401
from orchestrator.agents.task.finish import own_last_comment, recap, report  # noqa: F401
from orchestrator.agents.task.one import _fill_repos, run_one_task, task_one  # noqa: F401
