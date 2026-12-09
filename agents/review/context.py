"""Что видит модель кроме кода: описание MR, задача из Jira, уже написанное в MR, мои треды с голосами."""

from __future__ import annotations


def is_mine(n: dict, me: str, mr: dict | None = None) -> bool:
    """Реплика ассистента ревью (или моя ручная — в чужом MR, где я ревьюер)."""
    v = n.get("voice")
    if v is None:  # без разметки голосов (фейки, старые данные) — по автору
        return n.get("author") == me
    return v == "ai:review" or (v == "me" and not (mr or {}).get("mine"))


def description(mr) -> str:
    return f"## Описание MR (написал автор)\n{(mr.get('description') or '(описания нет)')[:6000]}"


def existing(mr, skip=()) -> str:
    """Уже написанное в MR; skip — id тредов, которые и так идут в промпт целиком (мои открытые в сопровождении):
    дубль `existing` и `threads` (аудит сессий 21.11)."""
    rows = []
    for t in mr.get("threads", []) + mr.get("my_threads", []):
        if t.get("id") in skip:
            continue
        body = t.get("text") or ((t.get("notes") or [{}])[0].get("body", ""))
        where = f"{t.get('path', '')}:{t.get('line', '')}" if t.get("path") else "общий"
        rows.append(f"- [{where}] {'(закрыт) ' if t.get('resolved') else ''}{body[:300]}")
    return "\n".join(rows) or "(пока пусто — комментариев нет)"


def task(ctx, gl, mr) -> str:
    """Задача MR (ключ в ветке/заголовке): описание тикета, для моей задачи — план демона, другие MR задачи.
    Ревью сверяет MR с задачей: описание MR пишет автор, «не сделал X» оттуда не видно (21.11: соответствие
    задаче проверял отдельный task-review в обход MR — без следа в тредах)."""
    from orchestrator.core.services import units
    from orchestrator.agents.shared.session import parent_ticket

    key = parent_ticket(mr)
    jira = ctx.services.jira
    if not key:
        return ""
    try:
        rows = jira.search(f"key = {key}", limit=1, desc_max=4000)
    except Exception:  # noqa: BLE001 — без Jira ревью идёт по коду
        return ""
    if not rows:
        return ""
    tk = rows[0]
    parts = [
        f"## Задача {key} «{tk.get('summary', '')}» [{tk.get('status', '')}]\n"
        + ((tk.get("description") or "").strip() or "(описания нет)")
    ]
    plan = units.get(ctx.ledger, key, "plan") or {}
    if mr.get("mine") and plan.get("steps"):
        from orchestrator.agents.task import plan_text

        parts.append("## План задачи (по репам)\n" + plan_text(plan["steps"])[:2500])
    try:
        sib = [m for m in gl.mrs_for_ticket(key, state="all") if m["id"] != mr["id"] and m.get("state") != "closed"]
    except Exception:  # noqa: BLE001
        sib = []
    if sib:
        parts.append(
            "## Другие MR этой задачи\n"
            + "\n".join(f"- {m['id']} [{m.get('state', '')}] — {m.get('title', '')[:100]}" for m in sib)
        )
    return "\n\n" + "\n\n".join(parts)


def render_threads(threads, me: str, mr: dict | None = None) -> str:
    if not threads:
        return "(открытых тредов нет — только посмотри новые изменения)"
    out = []
    for t in threads:
        mine = sum(1 for n in t["notes"][1:] if is_mine(n, me, mr))
        talk = "\n".join(f"  [{_voice(n, me, mr)}] {n['body'][:800]}" for n in t["notes"])
        out.append(
            f"### тред {t['id']}  [{t.get('path') or 'общий'}:{t.get('line') or ''}]  — моих ответов: {mine}\n{talk}"
        )
    return "\n\n".join(out)


def _voice(n: dict, me: str, mr: dict | None) -> str:
    if is_mine(n, me, mr):
        return "я (ревью)"
    v = n.get("voice") or n.get("author", "?")
    return {"me": "автор MR (владелец аккаунта, сам)", "ai:fix_comments": "автор MR (ассистент правок)"}.get(v, v)
