"""Единица работы — одно место, где собрано состояние тикета / MR (docs/assistant_plan.md, «Структура», шаг 1).

Раньше картину работы каждый читатель (orc_status, дайджест, close_plan, каталог сессий) собирал сам из десятка
групп ключей ledger — и они расходились (ADAS-54609: «нет выводов анализа» и «MR влиты — в Done» одновременно).
Теперь читатели берут load(): те же ключи, но решения «это анализ?», «сколько MR влито из плана?», «что ждём» —
в одном месте. Писатели пока пишут в прежние ключи (переезд — по мере правок): этот модуль их знает.

Ключи (источники): task.<KEY>.plan / .context / .wait, ticket_mrs.<KEY>, task_review.<KEY>, analysis_review.<KEY>,
close.<KEY>, card.<unit>.events, mm.thread.* / mm.follow.* (треды), opencode.session.<KEY>.
Только ledger (get_state / states / _q) — годится и демону, и MCP (только чтение).
"""

from __future__ import annotations

import json

from . import cards


def _j(led, key: str) -> dict:
    try:
        v = json.loads(led.get_state(key, "") or "{}")
        return v if isinstance(v, dict) else {}
    except (ValueError, TypeError):
        return {}


def load(led, key: str) -> dict:
    """Состояние единицы работы key («ADAS-N» или «mr:<group/proj!N>»)."""
    ticket = "" if key.startswith("mr:") else key
    plan = _j(led, f"task.{key}.plan") if ticket else {}
    review = _j(led, f"task_review.{key}") if ticket else {}
    analysis = _j(led, f"analysis_review.{key}") if ticket else {}
    mrs = (_j(led, f"ticket_mrs.{key}").get("mrs") or []) if ticket else []
    is_analysis = plan.get("type") == "analysis" or review.get("code_task") is False or bool(analysis)
    expected = sorted({s["repo"] for s in plan.get("steps") or [] if s.get("repo")}) if not is_analysis else []
    merged = {m.get("project") for m in mrs if m.get("state") == "merged"}
    return {
        "key": key,
        "ticket": ticket,
        "plan": plan,
        "context": cards.context(led, key),
        "wait": cards.wait(led, key),
        "review": review,
        "analysis": analysis,
        "mrs": mrs,
        "open_mrs": [m for m in mrs if m.get("state") == "opened"],
        "merged_mrs": [m for m in mrs if m.get("state") == "merged"],
        "is_analysis": is_analysis,
        "expected_repos": expected,
        "merged_repos": sorted(r for r in expected if r in merged),
        "close": _j(led, f"close.{key}"),
        "events": cards.events(led, key, 8),
        "threads": cards.threads(led, key),
        "session": led.get_state(f"opencode.session.{key}", "") or "" if ticket else "",
    }


def analysis_open(u: dict) -> bool:
    """Задача на анализ, выводы которой не полные — закрывают выводы, а не MR."""
    return u["is_analysis"] and not (u["analysis"].get("complete") and not u["analysis"].get("missing"))


def can_close_by_mrs(u: dict) -> bool:
    """Все MR влиты, ничего не ждём, пробелов ревью нет и это не незакрытый анализ — тикет можно переводить в Done."""
    return bool(u["merged_mrs"]) and not u["open_mrs"] and not u["wait"] and not u["review"].get("gaps") \
        and not analysis_open(u)


def pipeline(u: dict) -> str:
    """Где задача в конвейере одной строкой: MR k из n по плану, ревью задачи, выводы анализа."""
    parts = []
    if u["expected_repos"]:
        parts.append(f"MR смержено {len(u['merged_repos'])} из {len(u['expected_repos'])}")
    rv, ar = u["review"], u["analysis"]
    if rv.get("code_task") is False:
        parts.append("задача на анализ")
    elif rv:
        parts.append("ревью задачи: чисто" if rv.get("done") else f"ревью задачи: пробелов {len(rv.get('gaps') or [])}")
    if ar:
        parts.append("выводы полные" if ar.get("complete") else f"нет вывода по {len(ar.get('missing') or [])} п.")
        if ar.get("contradictions"):
            parts.append(f"❗ противоречий в выводах {len(ar['contradictions'])}")
    return "; ".join(parts)
