"""Как пункты видны: «ждём / напомнить» для «до закрытия» (steps), «⏳ ВИСИТ» для дайджеста и «что висит» (lines)."""

from __future__ import annotations

import time

from orchestrator.services import identity, units
from orchestrator.agents.care.tickets.open_items.store import INBOX, ME, OTHERS, open_list


def steps(led, unit: str, nudge_days: float = 2) -> list[dict]:
    """Для close_plan: открытые пререквизиты — «ждём» (другие); дольше nudge_days — ещё «напомнить» (я)."""
    out = []
    for p in open_list(led, unit, OTHERS):
        if p["kind"] == "step":
            continue
        age = int((time.time() - p["since"]) // 86400)
        out.append({"who": OTHERS, "what": f"ждём: {p['what']} ({age} дн.)", "prereq": True})
        if age >= nudge_days and p["kind"] not in ("package", "ride", "build"):
            out.append(
                {
                    "who": ME,
                    "what": f"напомнить{' ' + p['who'] if p.get('who') else ''}: {p['what']} ({age} дн.)",
                    "prereq": True,
                }
            )
    return out


def hanging(led, limit: int = 15) -> list[dict]:
    """Все открытые пункты (кроме шагов — они в «до закрытия»), самые старые первыми — дайджест / «что висит»."""
    rows = []
    for unit, v in units.scan(led, "open").items():
        for p in (v or {}).get("items") or []:
            if not p.get("closed_at") and p["kind"] != "step":
                rows.append({**p, "unit": unit})
    return sorted(rows, key=lambda p: p["since"])[:limit]


def lines(led, limit: int = 15) -> list[str]:
    out = []
    for p in hanging(led, limit):
        age = int((time.time() - p["since"]) // 86400)
        where = (
            ""
            if p["unit"] == INBOX
            else (
                f"[{p['unit']}]({identity.jira_url().rstrip('/')}/browse/{p['unit']}) "
                if not p["unit"].startswith("mr:")
                else f"{p['unit'][3:]} "
            )
        )
        link = f" — [ссылка]({p['link']})" if p.get("link") and "](" not in p["what"] else ""
        out.append(f"- {age} дн. · {p['owner']} · {where}{p['what'][:150]}{link}")
    return out
