"""jira_comments — комментарии людей в моих тикетах Jira, как треды ревью в MR (gitlab_comments).

Тикеты — мои открытые (JQL `jira.poll`). Новые комментарии людей — коллег и мои без подписи ИИ — после
последнего ответа ассистента, не старше `jira_comments.max_age_days`, не роботы (GitLab Robot) и не
служебные (orc-backlog). По тикету — один ход триажа в СЕССИИ ЗАДАЧИ (opencode.session.<тикет>,
orc-reader, только чтение): по каждому комментарию answer / work / human / ignore — как gitlab_comments.
  answer — ответ комментарием в тикет: упоминание автора [~login], подпись ИИ (видимая — тега в Jira нет);
  work   — понятно, ЧТО сделать: правка в моём MR задачи (второй ход той же сессии, orc-dev в чекауте
           ветки MR, посадка — gitlab_comments._land: lock-файлы → стиль → сборка → коммит → push) или работа
           на чтение (анализ бегов/CI/кода, orc-reader со скиллом bag-analysis); итог — ответом в тикет;
  human  — «❗ к тебе» в канал: решение, сроки, спор, неясно что делать — решает владелец;
  ignore — информационное.
Дедуп — по id комментария (jc_seen); сорвавшийся ход модели не помечает — следующий прогон повторит.
"""

from __future__ import annotations

import re
import time

from contextlib import ExitStack

from ..core import ForEach, Limit, Produce, registry
from ..core.context import mr_short
from ..core.errors import SkipItem
from ..services import identity, repo_lock
from ..services.disclosure import role_of
from . import prompts
from .taskctx import (DEV, READER, engine, lockdir, open_task_session, repo_dir, save_session, session_key,
                      tracedir, workspace)

ANSWER, WORK, HUMAN, IGNORE = "answer", "work", "human", "ignore"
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


def _ticket_mrs(ctx, key: str) -> list[dict]:
    """Мои открытые MR задачи (по ключу в заголовке/ветке) — куда можно класть правки."""
    gl = ctx.services.gitlab
    if gl is None or not hasattr(gl, "mrs_for_ticket"):
        return []
    out = []
    for m in gl.mrs_for_ticket(key):
        full = gl.get_mr(m["id"]) if hasattr(gl, "get_mr") else m
        if full and full.get("mine"):
            out.append(full)
    return out


def _turn(ctx, eng, prompt, sid, agent, tag):
    data, new = eng.run_json(prompt, cwd=workspace(ctx), resume=sid, agent=agent,
                             stream_path=f"{tracedir(ctx)}/oc-{tag}-{ctx.run_id}.jsonl")
    return (data if isinstance(data, dict) else None), (new or sid)


def _do_work(ctx, eng, sid, key, works: list[tuple[int, dict]], mr: dict | None):
    """Второй ход той же сессии: задачи `work` (по одному MR или на чтение без MR).
    → ({n: {summary, result}}, {n: reason}, sha|'', pushed, sid, failed)."""
    from .gitlab_comments import _land  # посадка правки — та же, что у тредов ревью

    tasks = "\n".join(f"#{n} {v.get('task') or v.get('why') or ''}" for n, v in works)
    with ExitStack() as stack:
        wt = None
        if mr is not None:
            stack.enter_context(repo_lock(lockdir(ctx), mr["project"]))
            wt = ctx.services.git.prepared_checkout(mr["project"], mr.get("branch", "")) if ctx.services.git else None
            if wt is None:
                return {}, {n: "нет чекаута ветки MR" for n, _ in works}, "", False, sid, False
        where = (prompts.render("jira_comments.work_mr", mr=mr["id"], repo=repo_dir(ctx, wt.path),
                                rules=prompts.text("gitlab_comments.fix_rules"))
                 if mr is not None else prompts.text("jira_comments.work_read"))
        data, sid = _turn(ctx, eng, prompts.render("jira_comments.work", ticket=key, where=where, tasks=tasks),
                          sid, DEV if mr is not None else READER, "jirawork")
        if data is None:
            if wt is not None and ctx.services.git.dirty(wt.path):
                from ..services.repo import discard
                discard(wt.path, "HEAD")
            return {}, {}, "", False, sid, True  # ход сорвался — не помечаем, следующий прогон повторит
        done = {}
        for it in data.get("addressed") or []:
            try:
                done[int(str(it.get("n", "")).lstrip("#"))] = {"summary": str(it.get("summary") or ""),
                                                                "result": str(it.get("result") or "")}
            except ValueError:
                continue
        skipped = {}
        for it in data.get("skipped") or []:
            try:
                skipped[int(str(it.get("n", "")).lstrip("#"))] = str(it.get("reason") or "")
            except ValueError:
                continue
        pushed, sha = False, ""
        if wt is not None:
            msg = "fix: " + "; ".join(d["summary"] for d in done.values())[:200] + f" ({key})"
            pushed, sha = _land(ctx, mr, wt, bool(done), msg)
        return done, skipped, sha, pushed, sid, False


@registry.agent("jira_comments.handle_one")
def handle_one(ctx, item):
    jira, key = ctx.services.jira, item["key"]
    comments = item["comments"]
    eng = engine(ctx, "jira_comments")
    skey = session_key(ticket=key)
    sid, prefix = open_task_session(ctx, skey, key, None, "jira-ctx", eng=eng)
    mrs = _ticket_mrs(ctx, key)
    mrs_txt = "\n".join(f"- {m['id']} «{m.get('title', '')}» (ветка {m.get('branch', '')})" for m in mrs) or "(нет)"
    prompt = prompts.render("jira_comments.triage", context=prefix, ticket=key, title=item.get("title", ""),
                            url=_url(key), comments=_render(comments), mrs=mrs_txt)
    data, sid = _turn(ctx, eng, prompt, sid, READER, "jiracomments")
    if data is None or "items" not in data:
        raise SkipItem(f"{key}: ответ модели не разобран — повторю")  # не помечаем: следующий прогон
    by_n = {}
    for it in data.get("items") or []:
        try:
            by_n[int(str(it.get("n", "")).lstrip("#"))] = it
        except ValueError:
            continue
    counts = {ANSWER: 0, WORK: 0, HUMAN: 0, IGNORE: 0}
    # work: по MR (правка) или на чтение (None); не больше max_works за тикет — остальное следующим прогоном
    by_mr = {m["id"]: m for m in mrs}
    works = [(n, by_n[n]) for n in sorted(by_n) if by_n[n].get("verdict") == WORK and n <= len(comments)]
    later = {n for n, _ in works[int(ctx.settings.get("jira_comments.max_works", 3)):]}
    done, skipped, failed, landed = {}, {}, set(), {}
    groups: dict = {}
    for n, v in works:
        if n in later:
            continue
        target = str(v.get("mr") or "").strip()
        groups.setdefault(target if target in by_mr else "", []).append((n, v))
    for target, ws in groups.items():
        d, sk, sha, pushed, sid, bad = _do_work(ctx, eng, sid, key, ws, by_mr.get(target))
        if bad:
            failed |= {n for n, _ in ws}
            continue
        done.update(d)
        skipped.update(sk)
        for n in d:
            landed[n] = (target, sha, pushed)
    links = []
    for n, c in enumerate(comments, 1):
        v = by_n.get(n) or {"verdict": HUMAN, "why": "триаж не ответил"}
        verdict = v.get("verdict") if v.get("verdict") in counts else HUMAN
        if n in later or n in failed:  # сверх лимита / ход сорвался — следующий прогон, без пометки
            continue
        reply = str(v.get("reply") or "").strip()
        if verdict == WORK:
            target, sha, pushed = landed.get(n, ("", "", False))
            if n in done and (not target or pushed):
                d = done[n]
                reply = f"Сделал: {d['summary'].rstrip('.')}."
                if target and sha:
                    m = by_mr[target]
                    reply += f" Коммит `{sha}` в [{mr_short(target)}|{m.get('web_url', '')}]."
                if d["result"]:
                    reply += "\n\n" + d["result"].strip()
                verdict = ANSWER
            else:
                v = {**v, "why": skipped.get(n) or (f"правка не легла (сборка/проверки): {v.get('task', '')}"
                                                    if n in done else v.get("why") or v.get("task", ""))}
                verdict = HUMAN
            counts[WORK] += verdict == ANSWER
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
        if not (verdict == ANSWER and str(by_n.get(n, {}).get("verdict")) == WORK):
            counts[verdict] += 1
        ctx.ledger.audit(f"jira_comments.{verdict}", key, "dry" if ctx.dry_run else "ok",
                         f"#{c['id']} {str(v.get('why') or '')[:80]}", run_id=ctx.run_id)
        if not ctx.dry_run:
            ctx.ledger.mark("jc_seen", c["id"])
    if links:
        ctx.report({"id": key, "web_url": _url(key)}, f"ответил на комментарии: {', '.join(links)}")
    if sid and not ctx.dry_run:
        save_session(ctx, skey, sid, "jiracomments", eng)
    ctx.log.info(f"jira {key}: answer={counts[ANSWER]} work={counts[WORK]} human={counts[HUMAN]} "
                 f"ignore={counts[IGNORE]} отложено={len(later | failed)}")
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
