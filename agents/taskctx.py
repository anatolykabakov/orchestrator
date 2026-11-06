"""build_task_context — единый контекст ЗАДАЧИ (как у человека), а не изоляция по комменту.

Эксперимент показал: flash-qwen слеп на изолированном комменте, но с полным контекстом
задачи (тикет + все MR задачи по репозиториям + их диффы + рунбуки репо) — решает верно
(находит механизм в соседнем MR, отвечает по существу). Рунбук закрывает «этап исследования
незнакомого репо». Контекст собирается один раз на тикет; переиспользуем в агентах.
"""
from __future__ import annotations

import re

from ..core import TaskSession


def parent_ticket(mr: dict) -> str:
    """ADAS-NNNNN из ветки/заголовка MR — ключ сессии задачи (кросс-репо единица)."""
    for s in (mr.get("branch", ""), mr.get("title", "")):
        m = re.search(r"ADAS-\d+", s or "")
        if m:
            return m.group(0)
    return ""


def session(ctx, ticket: str):
    """TaskSession по тикету или None (нет тикета → памяти по задаче нет)."""
    return TaskSession.from_ctx(ctx, ticket) if ticket else None


def recall_block(ctx, ticket: str) -> str:
    """Дистиллят прошлой работы по задаче (сводка + свежий хвост) или '' — для промпта.
    Единая точка подмешивания памяти: все агенты читают recall отсюда, не дублируя логику."""
    sess = session(ctx, ticket)
    digest = sess.digest() if sess else ""
    if not digest:
        return ""
    return ("ПРОШЛЫЕ РЕШЕНИЯ ПО ЗАДАЧЕ (память сессии: указатели/вердикты прошлых ранов):\n"
            + digest)


def build_task_context(ctx, ticket: str, diff_chars: int = 2500, max_mrs: int = 5,
                       recall: bool = True) -> str:
    gl = ctx.services.gitlab
    parts = []

    # 1. тикет
    summary = ""
    try:
        rows = ctx.services.jira.search(f"key = {ticket}")
        if rows:
            summary = rows[0].get("summary", "")
    except Exception:  # noqa: BLE001
        pass
    parts.append(f"ЗАДАЧА {ticket}" + (f": {summary}" if summary else ""))

    # 2. след задачи — MR по репозиториям + их диффы
    footprint = (gl.mrs_for_ticket(ticket) if hasattr(gl, "mrs_for_ticket") else [])[:max_mrs]
    repos, mr_blocks = [], []
    for m in footprint:
        if m["project"] not in repos:
            repos.append(m["project"])
        try:
            d = gl.diff(m["id"])[:diff_chars]
        except Exception:  # noqa: BLE001
            d = "(дифф недоступен)"
        mr_blocks.append(f"=== {m['id']} (ветка {m['branch']}"
                         + (", draft" if m.get("draft") else "") + f") ===\n{d}")

    # 3. рунбуки задействованных репо (исследование незнакомого репо закрыто)
    rbs = [f"# рунбук {r}\n{rb}" for r in repos
           if (rb := ctx.services.runbooks.get(r))]
    if rbs:
        parts.append("РУНБУКИ РЕПОЗИТОРИЕВ ЗАДАЧИ:\n" + "\n\n".join(rbs))
    if mr_blocks:
        parts.append("MR ЗАДАЧИ И ИХ ДИФФЫ:\n" + "\n\n".join(mr_blocks))

    # 4. память задачи (recall) — прошлые решения/трейс, единой точкой (Фаза 5)
    if recall and (rb := recall_block(ctx, ticket)):
        parts.append(rb)
    return "\n\n".join(parts)
