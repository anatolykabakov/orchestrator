"""Маршрутизация задачи: тикет (ADAS-NNNNN) как ключ сессии opencode (кросс-репо единица).

Контекст задачи теперь собирает opencode сам (read/grep/bash + MCP gitlab_file/grep/mr_diff),
а память — в сессиях opencode (ledger: ticket→ses_id). Здесь только определение тикета.
"""

from __future__ import annotations

import re

# ссылка на MR: 'group/proj!iid' или gitlab-URL /merge_requests/<iid>
_MR_REF = re.compile(r"[\w./-]+![0-9]+")
_MR_URL = re.compile(r"https?://\S+/-/merge_requests/\d+")


def parent_ticket(mr: dict) -> str:
    """ADAS-NNNNN из ветки/заголовка MR — ключ сессии задачи (кросс-репо единица)."""
    for s in (mr.get("branch", ""), mr.get("title", "")):
        m = re.search(r"ADAS-\d+", s or "")
        if m:
            return m.group(0)
    return ""


def resolve_ticket(ctx, text: str, mr: dict | None = None) -> str:
    """Тикет для произвольного сообщения: явный MR → ADAS-NNNNN в тексте → ссылка на MR."""
    if mr:
        t = parent_ticket(mr)
        if t:
            return t
    m = re.search(r"ADAS-\d+", text or "")
    if m:
        return m.group(0)
    gl = ctx.services.gitlab
    ref = _MR_URL.search(text or "") or _MR_REF.search(text or "")
    if ref and hasattr(gl, "get_mr"):
        try:
            got = gl.get_mr(ref.group(0))
            if got:
                return parent_ticket(got)
        except Exception:  # noqa: BLE001
            pass
    return ""
