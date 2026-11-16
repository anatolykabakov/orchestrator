"""interventions — журнал моих ручных вмешательств и недельный разбор (docs/assistant_plan.md, этап 5).

Метрика «ассистент снимает рутину»: что я сделал по своей работе сам (или через Claude), а не демон. Раз в неделю:
- мои коммиты в моих MR, которые не пушил демон (pushed.<sha> нет) — руками / через Claude;
- мои комментарии в моих тикетах без подписи ИИ;
- мои команды @qwen (что прошу у демона — тоже рутина, которую можно делать без просьбы).
Сводка мне + ход модели: 1–3 повторяющихся действия → кандидаты в сценарии (care/scenarios) или правила джоб.
"""

from __future__ import annotations

import datetime as dt
import os
import time
import urllib.parse as up

from ...core import Produce, registry
from .. import prompts
from ..taskctx import READER, engine, workspace

DAYS = 7


def _since() -> float:
    return time.time() - DAYS * 86400


def my_commits(ctx) -> list[str]:
    """Коммиты в моих открытых MR за неделю, которых демон не пушил: «MR: sha заголовок»."""
    gl = ctx.services.gitlab
    cli = getattr(gl, "cli", None)
    if cli is None:
        return []
    out = []
    try:
        mrs = [m for m in gl.open_mrs() if m.get("mine")]
    except Exception:  # noqa: BLE001
        return []
    now = dt.datetime.now(dt.timezone.utc)
    for m in mrs:
        proj, _, iid = m["id"].rpartition("!")
        try:
            rows = (
                cli.json("GET", f"/api/v4/projects/{up.quote(proj, safe='')}/merge_requests/{iid}/commits?per_page=50")
                or []
            )
        except Exception:  # noqa: BLE001
            continue
        for c in rows:
            try:
                at = dt.datetime.fromisoformat(str(c.get("committed_date", "")).replace("Z", "+00:00"))
            except ValueError:
                continue
            if (now - at).total_seconds() > DAYS * 86400 or ctx.ledger.get_state(
                f"pushed.{str(c.get('id', ''))[:40]}", ""
            ):
                continue
            if "robot" in str(c.get("author_name", "")).lower():
                continue  # CI-робот — не я (его коммиты видит precheck)
            out.append(f"{m['id'].rsplit('/', 1)[-1]}: {str(c.get('id', ''))[:9]} {str(c.get('title', ''))[:90]}")
    return out


def my_comments(ctx) -> list[str]:
    """Мои комментарии в моих тикетах за неделю без подписи ИИ."""
    from ...services import identity
    from ...services.disclosure import role_of

    jira = ctx.services.jira
    if jira is None or not hasattr(jira, "search") or not hasattr(jira, "comments_full"):
        return []
    me = identity.login() if hasattr(identity, "login") else ""
    out = []
    try:
        tickets = jira.search("assignee = currentUser() AND updated >= -7d ORDER BY updated DESC", limit=30)
    except Exception:  # noqa: BLE001
        return []
    for t in tickets:
        try:
            cs = jira.comments_full(t["key"])
        except Exception:  # noqa: BLE001
            continue
        for c in cs:
            if c.get("at", 0) < _since() or (me and c.get("login") != me) or role_of(c.get("body", "")):
                continue
            out.append(f"{t['key']}: {' '.join(str(c.get('body') or '').split())[:110]}")
    return out


def my_requests(ctx) -> list[str]:
    """Мои команды @qwen за неделю (из audit) — что прошу у демона словами."""
    rows = ctx.ledger._q(
        "SELECT action, detail FROM audit WHERE at > ? AND action IN ('chat.reply','chat.queued',"
        "'chat.task','inbox.ticket') ORDER BY at",
        (_since(),),
    )
    return [f"{a.split('.')[-1]}: {' '.join(str(d or '').split())[:100]}" for a, d in rows if d]


@registry.agent("interventions.collect")
def collect(ctx, _p):
    data = {"commits": my_commits(ctx), "comments": my_comments(ctx), "requests": my_requests(ctx)}
    ctx.log.info("interventions: " + ", ".join(f"{k}={len(v)}" for k, v in data.items()))
    return data


@registry.agent("interventions.review")
def review(ctx, data: dict):
    """Сводка мне + 1–3 кандидата в сценарии (ход модели по списку, без инструментов)."""

    def block(title, rows, n=25):
        return f"{title} ({len(rows)}):\n" + "\n".join(f"- {r}" for r in rows[:n]) if rows else f"{title}: нет"

    text = "\n\n".join(
        [
            block("Мои коммиты (не демон)", data["commits"]),
            block("Мои комментарии в тикетах", data["comments"]),
            block("Мои просьбы @qwen", data["requests"]),
        ]
    )
    ideas = []
    if any(data.values()):
        tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
        try:
            got, _ = engine(ctx, "interventions").run_json(
                prompts.render("interventions.review", days=DAYS, text=text[:12000]),
                cwd=workspace(ctx),
                agent=READER,
                stream_path=os.path.join(tracedir, f"oc-interventions-{ctx.run_id}.jsonl"),
            )
            ideas = (
                [i for i in (got or {}).get("ideas") or [] if isinstance(i, dict) and i.get("what")][:3]
                if isinstance(got, dict)
                else []
            )
        except Exception as e:  # noqa: BLE001 — сводка и без идей полезна
            ctx.log.info(f"interventions: разбор не вышел ({type(e).__name__})")
    head = (
        f"вмешательства за {DAYS} дн: коммитов {len(data['commits'])}, комментариев {len(data['comments'])}, "
        f"просьб @qwen {len(data['requests'])}"
    )
    lines = [head] + [f"  кандидат в сценарий: {i['what'][:160]} — {str(i.get('how') or '')[:160]}" for i in ideas]
    ctx.report("", "\n".join(lines), once=f"interventions:{time.strftime('%Y%W')}")
    if not ctx.dry_run:
        import json

        ctx.ledger.set_state(
            "interventions.last", json.dumps({"at": time.time(), **data, "ideas": ideas}, ensure_ascii=False)
        )
    return {"counts": {k: len(v) for k, v in data.items()}, "ideas": ideas}


interventions = registry.pipeline("interventions", [Produce(lambda ctx: None), collect, review])
