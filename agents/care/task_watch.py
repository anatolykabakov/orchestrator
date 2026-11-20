"""Ревью задач по профилю (джоба с params {profile}): закрытые — выполнены ли условия закрытия, в работе — не висят ли.

Профиль — `task_watch.<имя>` в settings: jql (охват), channel (куда пост), title, closed_days, stale_days. Один тик:
1. закрытые за closed_days (каждая — раз на закрытие): ход модели на чтение — описание, комментарии (план, DoD,
   «после мержа проверить…» — то, что теряется при закрытии через «Closes»), MR задачи с диффом. Невыполненный пункт
   засчитывается только с дословной цитатой из задачи (task_review.verify);
2. в работе без обновлений дольше stale_days — раз на такой период;
3. итог — одним постом в канал профиля: ✅ закрыта / ⚠️ закрыта, не выполнено (цитаты) / ⏳ без движения.
Джобы: task-watch-aw (задачи AW, ~adas-aw), task-watch-mine (мои, канал оркестратора) — config/jobs.yaml.
"""

from __future__ import annotations

import datetime as dt
import time

from ...core import registry
from .. import prompts, work


def _profile(ctx, p) -> tuple[str, dict]:
    name = str((p or {}).get("profile") or "")
    prof = ctx.settings.get(f"task_watch.{name}", {}) or {}
    if not name or not prof.get("jql"):
        raise ValueError(f"task_watch: профиль «{name}» не задан (task_watch.<имя>.jql в settings)")
    return name, prof


def _days_since(iso: str) -> float:
    try:
        t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00").replace("+0000", "+00:00"))
    except ValueError:
        return 0.0
    return (dt.datetime.now(dt.timezone.utc) - t).total_seconds() / 86400


def _url(ctx, key: str) -> str:
    return str(ctx.settings.get("jira.url", "https://jira.e-kama.com")).rstrip("/") + f"/browse/{key}"


@registry.agent("task_watch.collect")
def collect(ctx, p):
    """Закрытые и зависшие задачи профиля → {"profile", "closed": [...], "stale": [...]}."""
    name, prof = _profile(ctx, p)
    jira = ctx.services.jira
    q = f"({prof['jql']})"
    closed = jira.search(
        f"{q} AND statusCategory = Done AND resolutiondate >= -{int(prof.get('closed_days', 3))}d", limit=50
    )
    closed = [
        t for t in closed if not ctx.ledger.done("task_watch.closed", f"{name}:{t['key']}:{t.get('resolved', '')}")
    ]
    days = int(prof.get("stale_days", 5))
    stale = jira.search(f'{q} AND statusCategory = "In Progress" AND updated <= -{days}d', limit=50)
    stale = [
        t for t in stale if not ctx.ledger.done("task_watch.stale", f"{name}:{t['key']}:{t.get('updated', '')[:10]}")
    ]
    return {"profile": name, "prof": prof, "closed": closed, "stale": stale}


def review(ctx, t: dict) -> dict:
    """Закрытая задача → {"done": bool, "missing": [{"quote", "missing"}], "summary"}."""
    from ..taskctx import READER
    from . import task_review
    from .ticket_mrs import all_mrs

    key = t["key"]
    comments = ctx.services.jira.comments_full(key) or []
    talk = "\n\n".join(f"[{c.get('author', '')}, {str(c.get('at', ''))[:10]}]\n{c.get('body', '')}" for c in comments)
    text = f"{t.get('summary', '')}\n\n{t.get('description', '')}"
    mrs = all_mrs(ctx, key)
    prompt = prompts.render(
        "task_watch.closed",
        ticket=key,
        ticket_text=text[:20000],
        comments=talk[-20000:] or "(комментариев нет)",
        mrs="\n".join(f"- {m['id']} ({m.get('state')}) «{m.get('title', '')}»" for m in mrs) or "(MR нет)",
        diff=task_review._diff_file(ctx, key, mrs) if mrs else "(MR нет — диффа нет)",
    )
    data, _ = work.turn(ctx, ctx_engine(ctx), prompt, "", READER, "taskwatch")
    if not isinstance(data, dict) or "done" not in data:
        raise RuntimeError(f"{key}: ответ ревью задачи не разобран — повторю")
    missing = task_review.verify(data.get("missing") or [], f"{text}\n\n{talk}", set())
    return {"done": not missing, "missing": missing, "summary": str(data.get("summary", ""))[:300]}


def ctx_engine(ctx):
    from ..taskctx import engine

    return engine(ctx, "task_review")


def _line(ctx, t: dict) -> str:
    who = f" — {t['assignee']}" if t.get("assignee") else ""
    return f"[{t['key']}]({_url(ctx, t['key'])}) {t.get('summary', '')[:90]}{who}"


@registry.agent("task_watch.report")
def report(ctx, got):
    """Ревью закрытых, пост в канал профиля, отметки «уже сказано»."""
    name, prof = got["profile"], got["prof"]
    ok, bad, failed = [], [], []
    for t in got["closed"]:
        try:
            r = review(ctx, t)
        except Exception as e:  # noqa: BLE001 — не разобрали — в следующий тик
            failed.append(t["key"])
            ctx.log.info(f"task_watch {name}: {t['key']} не разобран ({type(e).__name__}: {e})")
            continue
        (ok if r["done"] else bad).append((t, r))
    lines = []
    for t, r in ok:
        lines.append(f"✅ закрыта: {_line(ctx, t)}")
    for t, r in bad:
        lines.append(f"⚠️ закрыта, условия закрытия не выполнены: {_line(ctx, t)}")
        lines += [f"    • «{m['quote'][:160]}» — {m['missing'][:200]}" for m in r["missing"][:6]]
    for t in got["stale"]:
        lines.append(f"⏳ без движения {int(_days_since(t.get('updated', '')))} дн.: {_line(ctx, t)}")
    if lines and not ctx.dry_run:
        from ...services.disclosure import mark

        text = f"**{prof.get('title', name)}**\n" + "\n".join(lines)
        ctx.services.mattermost._c().create_post(str(prof["channel"]), mark(text, "task", where="mm"))
    if not ctx.dry_run:
        for t, _ in ok + bad:
            ctx.ledger.mark("task_watch.closed", f"{name}:{t['key']}:{t.get('resolved', '')}")
        for t in got["stale"]:
            ctx.ledger.mark("task_watch.stale", f"{name}:{t['key']}:{t.get('updated', '')[:10]}")
    ctx.log.info(f"task_watch {name}: закрыто ок {len(ok)}, не выполнено {len(bad)}, висят {len(got['stale'])}")
    return {"ok": len(ok), "not_done": len(bad), "stale": len(got["stale"]), "failed": failed, "at": time.time()}


task_watch = registry.pipeline("task_watch", [collect, report])
