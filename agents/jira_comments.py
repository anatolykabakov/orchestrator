"""jira_comments — комментарии людей в моих тикетах Jira, как треды ревью в MR (fix_comments).

Тикеты — мои открытые (JQL `jira.poll`). Новые комментарии людей — коллег и мои без подписи ИИ — после
последнего ответа ассистента, не старше `jira_comments.max_age_days`, не роботы (GitLab Robot) и не
служебные (orc-backlog). По тикету — один ход триажа в СЕССИИ ЗАДАЧИ (opencode.session.<тикет>,
orc-reader, только чтение): по каждому комментарию answer / human / ignore.
  answer — ответ комментарием в тикет: упоминание автора [~login], подпись ИИ (видимая — тега в Jira нет);
  human  — «❗ к тебе» в канал: просьба что-то сделать, решение, сроки, спор — решает владелец;
  ignore — информационное.
Дедуп — по id комментария (jc_seen); сорвавшийся ход модели не помечает — следующий прогон повторит.
"""

from __future__ import annotations

import re
import time

from ..core import ForEach, Limit, Produce, registry
from ..core.errors import SkipItem
from ..services import identity
from ..services.disclosure import role_of
from . import prompts
from .taskctx import READER, engine, open_task_session, save_session, session_key, tracedir, workspace

ANSWER, HUMAN, IGNORE = "answer", "human", "ignore"
_ROBOT = re.compile(r"GitLab Robot|gitlab-integration|mentioned this issue in", re.I)
_SERVICE = re.compile(r"orc-backlog", re.I)


def _url(key: str) -> str:
    return f"{identity.jira_url().rstrip('/')}/browse/{key}"


def pending(ctx, comments: list[dict], me: str) -> list[dict]:
    """Комментарии людей, ждущие ответа: после последнего ответа ассистента, свежие, не помеченные."""
    max_age = float(ctx.settings.get("jira_comments.max_age_days", 3)) * 86400
    last_ai = max((i for i, c in enumerate(comments) if role_of(c.get("body", ""))), default=-1)
    out = []
    for c in comments[last_ai + 1:]:
        body = c.get("body") or ""
        if role_of(body) or _ROBOT.search(f"{c.get('author', '')} {c.get('login', '')} {body[:200]}"):
            continue
        if _SERVICE.search(body[:200]) or not body.strip():
            continue
        if c.get("at") and time.time() - float(c["at"]) > max_age:
            continue
        if ctx.ledger.done("jc_seen", c.get("id", "")):
            continue
        out.append({**c, "mine": c.get("login") == me})
    return out


@registry.agent("jira_comments.poll")
def poll(ctx, _params):
    jira = ctx.services.jira
    if jira is None or not hasattr(jira, "comments_full"):
        ctx.log.info("jira_comments: Jira недоступна — пропуск")
        return []
    me = identity.login()
    out = []
    for t in jira.poll():
        key = t.get("id") or t.get("key")
        try:
            fresh = pending(ctx, jira.comments_full(key), me)
        except Exception as e:  # noqa: BLE001 — один тикет не роняет остальные
            ctx.log.warn(f"jira_comments {key}: {type(e).__name__}: {e}"[:200])
            continue
        if fresh:
            out.append({"key": key, "title": t.get("title", ""), "comments": fresh})
    ctx.log.info(f"jira_comments: тикетов с новыми комментариями — {len(out)}")
    return out


def _render(comments) -> str:
    return "\n\n".join(
        f"#{n} {c['author'] or c.get('login', '?')}{' (это владелец, сам)' if c['mine'] else ''}, "
        f"{time.strftime('%d.%m %H:%M', time.localtime(float(c['at'])))}:\n{c['body'].strip()[:3000]}"
        for n, c in enumerate(comments, 1))


@registry.agent("jira_comments.handle_one")
def handle_one(ctx, item):
    jira, key = ctx.services.jira, item["key"]
    comments = item["comments"]
    eng = engine(ctx, "jira_comments")
    skey = session_key(ticket=key)
    sid, prefix = open_task_session(ctx, skey, key, None, "jira-ctx", eng=eng)
    prompt = prompts.render("jira_comments.triage", context=prefix, ticket=key, title=item.get("title", ""),
                            url=_url(key), comments=_render(comments))
    data, new = eng.run_json(prompt, cwd=workspace(ctx), resume=sid, agent=READER,
                             stream_path=f"{tracedir(ctx)}/oc-jiracomments-{ctx.run_id}.jsonl")
    sid = new or sid
    if not isinstance(data, dict) or "items" not in data:
        raise SkipItem(f"{key}: ответ модели не разобран — повторю")  # не помечаем: следующий прогон
    by_n = {}
    for it in data.get("items") or []:
        try:
            by_n[int(str(it.get("n", "")).lstrip("#"))] = it
        except ValueError:
            continue
    counts = {ANSWER: 0, HUMAN: 0, IGNORE: 0}
    links = []
    for n, c in enumerate(comments, 1):
        v = by_n.get(n) or {"verdict": HUMAN, "why": "триаж не ответил"}
        verdict = v.get("verdict") if v.get("verdict") in counts else HUMAN
        reply = str(v.get("reply") or "").strip()
        if verdict == ANSWER and not reply:
            verdict = HUMAN
        who = c["author"] or c.get("login", "")
        if verdict == ANSWER:
            text = (f"[~{c['login']}] " if c.get("login") and not c["mine"] else "") + reply
            if ctx.acting("jira reply", f"{key} #{c['id']}"):
                jira.add_comment(key, text, role="jira")
            links.append(f"[{who}]({_url(key)}?focusedCommentId={c['id']})")
        elif verdict == HUMAN:
            ctx.report({"id": key, "web_url": _url(key)},
                       f"❗ к тебе: [коммент {who}]({_url(key)}?focusedCommentId={c['id']}) — "
                       f"{str(v.get('why') or c['body'])[:120]}", once=f"jc:{c['id']}")
        counts[verdict] += 1
        ctx.ledger.audit(f"jira_comments.{verdict}", key, "dry" if ctx.dry_run else "ok",
                         f"#{c['id']} {str(v.get('why') or '')[:80]}", run_id=ctx.run_id)
        if not ctx.dry_run:
            ctx.ledger.mark("jc_seen", c["id"])
    if links:
        ctx.report({"id": key, "web_url": _url(key)}, f"ответил на комментарии: {', '.join(links)}")
    if sid and not ctx.dry_run:
        save_session(ctx, skey, sid, "jiracomments", eng)
    ctx.log.info(f"jira {key}: answer={counts[ANSWER]} human={counts[HUMAN]} ignore={counts[IGNORE]}")
    return {"ticket": key, **counts}


@registry.agent("jira_comments.report")
def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"jira_comments готово: тикетов={len(results)} ответов={sum(r[ANSWER] for r in results)} "
                 f"тебе={sum(r[HUMAN] for r in results)}")
    return {"tickets": len(results), "details": results}


jira_comments = registry.pipeline(
    "jira_comments",
    [
        Produce(lambda ctx: None),
        poll,
        Limit(lambda ctx: ctx.settings.get("jira_comments.max_tickets_per_run", 3)),
        ForEach(handle_one, on_error="collect"),
        report,
    ],
)
