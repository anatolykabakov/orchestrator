"""Правка описания моего тикета Jira по просьбе в треде: заменить один фрагмент (old → new).

09.12 tsr!82: Дмитрий просил поправить в описании ADAS-52487 фразу, которую уже исправили в MR, — демон умел только
читать тикет и отдал тред мне. Правила:
  * только мой тикет (assignee = я) — чужое описание не трогаем;
  * рамки автономии `ticket_edit` (свой тикет по чужой просьбе — notify: сделать и строкой мне);
  * old должен быть в описании ровно один раз — меняем только его, остальное описание не трогаем;
  * повтор хода после правки (old уже нет, new есть один раз) — сделано, не ошибка.
"""

from __future__ import annotations

from orchestrator.core import autonomy


def _short(s: str, n: int = 160) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def edit(ctx, req: dict, *, owner: bool) -> tuple[bool, str]:
    """req = {key, old, new} → (сделано, строка для ответа в тред | причина для меня)."""
    from orchestrator.agents.shared import act

    key = str(req.get("key") or "").strip()
    old = str(req.get("old") or "").replace("\r\n", "\n").strip()
    new = str(req.get("new") or "").replace("\r\n", "\n").strip()
    if not key or not old or not new or old == new:
        return False, f"правка описания {key or 'тикета'}: не ясно, что на что менять"
    mode = autonomy.mode(ctx, "ticket_edit", owner)
    if mode not in ("auto", "notify"):
        return False, f"правка описания {key}: решать тебе (рамки автономии ticket_edit: {mode})"
    if not act.mine_ticket(ctx, key):
        return False, f"{key} не мой тикет — описание не правлю"
    jira = ctx.services.jira
    desc = jira.description(key).replace("\r\n", "\n")
    done = f"Поправил описание {key}: «{_short(old)}» → «{_short(new)}»."
    if desc.count(old) != 1:
        if old not in desc and desc.count(new) == 1:  # уже поправлено прошлым ходом
            return True, done
        how = "не найден" if old not in desc else f"встречается {desc.count(old)} раза"
        return False, f"правка описания {key}: фрагмент «{_short(old, 80)}» {how} — не правил"
    if ctx.dry_run:
        ctx.log.info(f"[dry] {done}")
        return True, done
    jira.set_description(key, desc.replace(old, new, 1))
    ctx.log.info(done)
    if mode == "notify":
        ctx.report(key, done)
    return True, done
