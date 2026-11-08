"""Промпты use-case'ов (план §6: промпты отдельно от логики, видимы в git).

Тексты лежат в config/prompts/*.md (как рунбуки в config/runbooks/) — редактируются
без правки кода. Здесь они только ЗАГРУЖАЮТСЯ и СОБИРАЮТСЯ под юзкейс: системный
промпт = роль + общий SOURCE_ORDER (+ хвост формата, где он был).
Тег ROLE:<role> в начале user-шаблона маршрутизирует офлайн ScriptedBackend.
"""

from __future__ import annotations

import os

_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config", "prompts")


def _p(name: str) -> str:
    with open(os.path.join(_DIR, name + ".md"), encoding="utf-8") as f:
        return f.read().rstrip("\n")


# общий порядок источников — включается в каждый системный промпт анализ-цикла
SOURCE_ORDER = _p("source_order")

# user-шаблоны (ROLE-тег + {placeholders}, заполняются .format в агентах)
REVIEW = _p("review")
VERIFY = _p("verify")
TRIAGE = _p("triage")
PLAN = _p("plan")
IMPLEMENT = _p("implement")
FIX_COMMENT = _p("fix_comment")
FIX_REPLY = _p("fix_reply")
DECIDE_IN_CONTEXT = _p("decide_in_context")
DECIDE_BATCH = _p("decide_batch")
DECIDE_SYS = _p("decide.sys")
FIX_COMMENTS_BATCH = _p("fix_comments_batch")
DIAGNOSE = _p("diagnose")
FIX_CI = _p("fix_ci")
JUDGE = _p("judge")
CHAT_SYS = _p("chat")

# системные промпты = роль + общий SOURCE_ORDER (+ хвост формата ответа)
REVIEW_SYS = _p("review.sys") + "\n\n" + SOURCE_ORDER
DIAGNOSE_SYS = (
    _p("diagnose.sys")
    + "\n\n"
    + SOURCE_ORDER
    + "\n\nЗатем выдай file:/cause:/fix: (fix: — готовый код для кодера, "
    "зеркалящий эталон, если причина — миграция API соседней репы)."
)
JUDGE_SYS = (
    _p("judge.sys") + "\n\n" + SOURCE_ORDER + "\n\nПотом вердикт:\nverdict: ok|no\nreason: <кратко>"
)

# системники кодера (aider/claude) под конкретную задачу
CODER_IMPLEMENT = _p("coder.implement")
CODER_FIX_COMMENT = _p("coder.fix_comment")
CODER_FIX_CI = _p("coder.fix_ci")

# хинт доступных read-only инструментов — дописывается к user анализ-циклов
TOOLS_HINT = _p("tools_hint")
