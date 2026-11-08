"""Промпты — в config/prompts/*.md (как рунбуки в config/runbooks/): правятся без кода, видны в git.

Имя файла — <юзкейс>.<ход>.md; общие для сессии задачи — session.*. Здесь только ЗАГРУЗКА и сборка
системников (роль + общий SOURCE_ORDER); данные подставляет агент через .format, поэтому
литеральные фигурные скобки в md (JSON-образцы) удвоены: {{ }}.
"""

from __future__ import annotations

import os

_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config", "prompts")


def _p(name: str) -> str:
    with open(os.path.join(_DIR, name + ".md"), encoding="utf-8") as f:
        return f.read().rstrip("\n")


# общий порядок источников — в системнике ревью
SOURCE_ORDER = _p("source_order")

# сессия задачи (taskctx): инструменты при резюме, дельта коммитов, холодный старт, повтор кодера
TOOLS_RESUME = _p("session.tools_resume")
TOOLS_NOTE = _p("session.tools_note").format(resume=TOOLS_RESUME) + "\n\n"
SESSION_DELTA = _p("session.delta")
BRIEF_MINE = _p("session.brief_mine")
BRIEF_FOREIGN = _p("session.brief_foreign")
BRIEF_TAIL = _p("session.brief_tail")
CODER_NUDGE = _p("session.coder_nudge")
RUNBOOK_HEAD = _p("runbook.head")

# fix_comments: триаж → фикс → описание (схема orchestra)
FC_TRIAGE = _p("fix_comments.triage")
FC_FIX = _p("fix_comments.fix")
FC_DESCRIPTION = _p("fix_comments.description")

# fix_pipeline: системник кодера + ход починки CI
CODER_FIX_CI = _p("coder.fix_ci")
FIX_CI_TURN = _p("fix_pipeline.fix_ci")

# task: план и реализация шага
PLAN_HEAD = _p("task.plan_head")
PLAN_REPLAN = _p("task.replan")
PLAN = _p("plan")
CODER_IMPLEMENT = _p("coder.implement")

# review: системник = роль + SOURCE_ORDER; ход ревью и отсев ложных находок
REVIEW_SYS = _p("review.sys") + "\n\n" + SOURCE_ORDER
REVIEW = _p("review")
REVIEW_WORKDIR = _p("review.workdir")
VERIFY = _p("verify")

# чаты (Mattermost и тред MR)
CHAT_SYS = _p("chat")
CHAT_TICKET = _p("chat.ticket")
CHAT_THREAD = _p("chat.thread")
CHAT_READONLY = _p("chat.readonly")

# дайджест: статус задачи в форке её сессии
DIGEST_STATUS = _p("digest.status")
