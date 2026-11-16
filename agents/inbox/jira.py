"""inbox/jira — адаптер Jira (пайплайн jira_comments): комментарии людей в моих тикетах Jira, как треды ревью в MR (gitlab_comments).

Тикеты — мои открытые (JQL `jira.poll`). Новые комментарии людей — коллег и мои без подписи ИИ — после
последнего ответа ассистента, не старше `jira_comments.max_age_days`, не роботы (GitLab Robot) и не
служебные (orc-backlog). По тикету — один ход триажа в СЕССИИ ЗАДАЧИ (opencode.session.<тикет>,
orc-reader, только чтение): по каждому комментарию answer / work / human / ignore — как gitlab_comments.
  answer — ответ комментарием в тикет: упоминание автора [~login], подпись ИИ (видимая — тега в Jira нет);
  work   — понятно, ЧТО сделать: задание уходит в очередь work (inbox/queue, комментарий помечен), джоба work
           делает второй ход той же сессии (agents/work.execute): правка в моём MR задачи (orc-dev в чекауте
           ветки MR, посадка — work.land: lock-файлы → стиль → сборка → коммит → push) или работа на чтение
           (анализ бегов/CI/кода, orc-reader со скиллом bag-analysis); итог — ответом в тикет «Сделал: …»,
           не вышло — «❗ к тебе»; ход сорвался — очередь повторит (inbox.work_attempts), затем «❗ к тебе»;
  human  — «❗ к тебе» в канал: решение, сроки, спор, неясно что делать — решает владелец;
  ignore — информационное.
Дедуп — по id комментария (jc_seen); сорвавшийся ход триажа не помечает — следующий прогон повторит.
"""

from __future__ import annotations

import re
import time

from ...core import ForEach, Limit, Produce, registry
from ...core.errors import SkipItem
from ...services import identity
from ...services.disclosure import role_of
from .. import prompts, work
from ..taskctx import READER, engine, lockdir, open_task_session, save_session, session_key
from . import act, core, queue
from .core import ANSWER, HUMAN, IGNORE, WORK
from ..care.ticket_mrs import my_tickets

WORK_KIND = "jira.work"
_ROBOT = re.compile(r"GitLab Robot|gitlab-integration|mentioned this issue in", re.I)
_SERVICE = re.compile(r"orc-backlog", re.I)


def _url(key: str) -> str:
    return f"{identity.jira_url().rstrip('/')}/browse/{key}"


def pending(ctx, comments: list[dict], me: str) -> list[dict]:
    """Комментарии людей, ждущие ответа: после последнего ответа ассистента, свежие, не помеченные."""
    max_age = float(ctx.settings.get("jira_comments.max_age_days", 3)) * 86400
    last_ai = max((i for i, c in enumerate(comments) if role_of(c.get("body", ""))), default=-1)
    out = []
    # после последнего ответа ИИ — плюс отложенные (сверх max_works): ответ в том же прогоне сдвигал last_ai,
    # и отложенные навсегда выпадали (ревью кода, H8)
    for i, c in enumerate(comments):
        if i <= last_ai and not core.seen(ctx, "jc_later", c.get("id", "")):
            continue
        body = c.get("body") or ""
        if role_of(body) or _ROBOT.search(f"{c.get('author', '')} {c.get('login', '')} {body[:200]}"):
            continue
        if _SERVICE.search(body[:200]) or not body.strip():
            continue
        if c.get("at") and time.time() - float(c["at"]) > max_age:
            continue
        if core.seen(ctx, "jc_seen", c.get("id", "")):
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
    for t in my_tickets(ctx):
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
        for n, c in enumerate(comments, 1)
    )


def _new_bag_passports(ctx, comments) -> str:
    """Бэги из новых комментариев (заезд-эксперимент, новые данные к анализу) → паспорта сборки фактом в триаж:
    версии из git_info на момент записи, а не из подписи в комментарии (ADAS-54813)."""
    from ..task import _BAG, _bag_passports, _prefetch_bags

    text = " ".join(c.get("body") or "" for c in comments)
    if not _BAG.search(text):
        return ""
    got = _bag_passports(ctx, _prefetch_bags(ctx, {"key": "", "summary": "", "description": text, "comments": []}))
    return prompts.block(prompts.render("jira_comments.passports", passports=got)) if got else ""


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


def _do_work(ctx, eng, sid, key, works: list[tuple[int, dict]], mr: dict | None, prefix: str = ""):
    """Второй ход той же сессии: задачи `work` (по одному MR или на чтение без MR) — agents/work.execute.
    → ({n: {summary, result}}, {n: reason}, sha|'', pushed, sid, failed)."""
    tasks = "\n".join(f"#{n} {v.get('task') or v.get('why') or ''}" for n, v in works)

    def prompt_for(repo):
        # prefix — дельта тёплой сессии или бриф, если восстановление контекста не вышло (задание из очереди
        # идёт отдельным прогоном — контекст триажа в этом ходе не подразумевается)
        return act.work_prompt(prefix, key, mr, tasks, repo)

    def message_for(done):
        return "fix: " + "; ".join(d["summary"] for d in done.values())[:200] + f" ({key})"

    return work.execute(ctx, eng, sid, mr, prompt_for, "jirawork", message_for, ns=[n for n, _ in works])


def _decide(ctx, v: dict, c: dict, by_mr: dict) -> dict:
    """Вердикт триажа → общая схема inbox/act (normalize + policy: мой MR, рамки автономии) → обратно в вердикты
    jira_comments (answer / work / human / ignore). Тот же разбор, что у упоминаний в MM."""
    d = act.normalize(v)
    if not d["verdict"]:
        return {**v, "verdict": HUMAN, "why": v.get("why") or "триаж не ответил"}
    mr = by_mr.get(d["mr"]) if d["verdict"] == "fix" else None
    if d["verdict"] == "fix" and not mr:
        d["verdict"] = "read" if not d["mr"] else "fix"  # «work» без MR задачи — работа на чтение, как раньше
    d = act.policy(ctx, d, owner=bool(c.get("mine")), mr=mr, ticket="")
    verdict = {"answer": ANSWER, "fix": WORK, "read": WORK, "human": HUMAN, "ignore": IGNORE}.get(d["verdict"], HUMAN)
    out = {**v, "verdict": verdict, "why": d.get("why") or v.get("why", "")}
    if d["verdict"] == "read":
        out["mr"] = ""
    if d.get("notify") and verdict == WORK:
        out["notify"] = True
    return out


@registry.agent("jira_comments.handle_one")
def handle_one(ctx, item):
    """Под локом сессии задачи: триаж комментариев не вклинивается в чужую цепочку ходов (аудит ponytail)."""
    from ...core.slots import session_chain

    with session_chain(session_key(ticket=item["key"]), lockdir(ctx)):
        return _handle_one(ctx, item)


def _handle_one(ctx, item):
    key = item["key"]
    comments = item["comments"]
    eng = engine(ctx, "jira_comments")
    skey, _ = core.session_for(core.Request("jira", ticket=key, reply_to=key), "")
    sid, prefix = open_task_session(ctx, skey, key, None, "jira-ctx", eng=eng)
    mrs = _ticket_mrs(ctx, key)
    mrs_txt = "\n".join(f"- {m['id']} «{m.get('title', '')}» (ветка {m.get('branch', '')})" for m in mrs) or "(нет)"
    prompt = prompts.render(
        "jira_comments.triage",
        context=prefix,
        ticket=key,
        title=item.get("title", ""),
        url=_url(key),
        comments=_render(comments),
        mrs=mrs_txt,
        passports=_new_bag_passports(ctx, comments),
    )
    data, sid = work.turn(ctx, eng, prompt, sid, READER, "jiracomments")
    if data is None or "items" not in data:
        raise SkipItem(f"{key}: ответ модели не разобран — повторю")  # не помечаем: следующий прогон
    by_mr = {m["id"]: m for m in mrs}
    by_n = {n: _decide(ctx, v, comments[n - 1], by_mr) for n, v in core.by_n(data).items() if 1 <= n <= len(comments)}
    counts = {ANSWER: 0, WORK: 0, HUMAN: 0, IGNORE: 0}
    # work: по MR (правка) или на чтение (None) — в очередь work, по заданию на группу; не больше max_works
    # за тикет — остальное следующим прогоном
    works = [(n, by_n[n]) for n in sorted(by_n) if by_n[n].get("verdict") == WORK and n <= len(comments)]
    later = {n for n, _ in works[core.limit(ctx, "jira_comments", "max_works", 3) :]}
    groups: dict = {}
    for n, v in works:
        if n in later:
            continue
        target = str(v.get("mr") or "").strip()
        groups.setdefault(target if target in by_mr else "", []).append((n, v))
    for target, ws in groups.items():
        _queue_work(ctx, key, ws, comments, by_mr.get(target))
    told = [comments[n - 1].get("author") or comments[n - 1].get("login", "") for n, v in works if v.get("notify")]
    if told:  # рамки автономии notify: работу по чужим комментариям беру сам — строкой мне
        ctx.report({"id": key, "web_url": _url(key)}, f"взял в работу по комментариям: {', '.join(told)}")
    links = []
    for n, c in enumerate(comments, 1):
        v = by_n.get(n) or {"verdict": HUMAN, "why": "триаж не ответил"}
        verdict = v.get("verdict") if v.get("verdict") in counts else HUMAN
        if n in later:  # сверх лимита — следующий прогон: метка «отложен», чтобы его не отсекло ответом ИИ
            core.mark(ctx, "jc_later", c["id"])
            continue
        reply = str(v.get("reply") or "").strip()
        if verdict == ANSWER and not reply:
            verdict = HUMAN
        who = c["author"] or c.get("login", "")
        if verdict == ANSWER:
            _answer(ctx, key, c, reply)
            links.append(f"[{who}]({_url(key)}?focusedCommentId={c['id']})")
        elif verdict == HUMAN:
            _human(ctx, key, c, v)
        counts[verdict] += 1
        ctx.ledger.audit(
            f"jira_comments.{verdict}",
            key,
            "dry" if ctx.dry_run else "ok",
            f"#{c['id']} {str(v.get('why') or '')[:80]}",
            run_id=ctx.run_id,
        )
        core.mark(ctx, "jc_seen", c["id"])  # work — в очереди: комментарий обработан, poll его больше не берёт
    if links:
        ctx.report({"id": key, "web_url": _url(key)}, f"ответил на комментарии: {', '.join(links)}")
    if sid and not ctx.dry_run:
        save_session(ctx, skey, sid, "jiracomments", eng)
    ctx.log.info(
        f"jira {key}: answer={counts[ANSWER]} work={counts[WORK]} (в очередь) human={counts[HUMAN]} "
        f"ignore={counts[IGNORE]} отложено={len(later)}"
    )
    return {"ticket": key, **counts}


def _answer(ctx, key, c, reply) -> None:
    """Ответ комментарием в тикет: упоминание автора (кроме моих), подпись ИИ."""
    text = (f"[~{c['login']}] " if c.get("login") and not c["mine"] else "") + reply
    # раз на комментарий: повтор задачи очереди (сбой на втором ответе) не дублирует уже отправленный (аудит ponytail, M2)
    ctx.effect(
        "jira reply",
        f"{key} #{c['id']}",
        lambda: ctx.services.jira.add_comment(key, text, role="jira"),
        audit="jira.reply",
        audit_target=key,
        detail=text[:120],
        mark=("jira_reply", f"{key}#{c['id']}"),
    )


def _human(ctx, key, c, v) -> None:
    who = c["author"] or c.get("login", "")
    core.to_human(
        ctx,
        {"id": key, "web_url": _url(key)},
        f"[коммент {who}]({_url(key)}?focusedCommentId={c['id']})",
        str(v.get("why") or c["body"])[:120],
        once=f"jc:{c['id']}",
    )


_MR_KEYS = ("id", "project", "branch", "target", "title", "web_url", "mine", "sha")


def _queue_work(ctx, key, ws, comments, mr) -> None:
    """Задания `work` одной группы (один MR или на чтение) → очередь work (inbox/queue); итог — в тикет."""
    ns = [n for n, _ in ws]
    payload = {
        "ticket": key,
        "mr": {k: mr[k] for k in _MR_KEYS if k in mr} if mr else None,
        "tasks": [[n, v] for n, v in ws],
        "comments": [
            {
                "n": n,
                **{k: comments[n - 1].get(k) for k in ("id", "author", "login", "mine")},
                "body": (comments[n - 1].get("body") or "")[:300],
            }
            for n in ns
        ],
    }
    queue.enqueue(ctx, WORK_KIND, f"{key}#{','.join(str(comments[n - 1]['id']) for n in ns)}", payload)


@queue.handler(WORK_KIND)
def run_queued(ctx, p) -> dict:
    """Задания `work` из очереди: второй ход сессии задачи (agents/work.execute) → ответ в тикет
    «Сделал: …» (+ коммит в MR, итог) или «❗ к тебе». Ход сорвался — исключение: очередь повторит.
    Под локом сессии задачи (порядок «сессия → репа»)."""
    from ...core.slots import session_chain

    with session_chain(session_key(ticket=p["ticket"]), lockdir(ctx)):
        return _run_queued(ctx, p)


def _run_queued(ctx, p) -> dict:
    key, mr = p["ticket"], p.get("mr")
    works = [(int(n), v) for n, v in p["tasks"]]
    eng = engine(ctx, "jira_comments")
    skey, _ = core.session_for(core.Request("jira", ticket=key, reply_to=key), "")
    sid, prefix = open_task_session(ctx, skey, key, None, "jira-ctx", eng=eng)
    done, skipped, sha, pushed, sid, bad = _do_work(ctx, eng, sid, key, works, mr, prefix)
    if sid and not ctx.dry_run:
        save_session(ctx, skey, sid, "jirawork", eng)
    if bad:
        raise RuntimeError(f"{key}: ход работы не разобран — повторю")
    tasks = dict(works)
    links, counts = [], {ANSWER: 0, HUMAN: 0}
    for c in p["comments"]:
        n, v = int(c["n"]), tasks[int(c["n"])]
        if n in done and (not mr or pushed):
            _answer(ctx, key, c, act.done_text(done[n], mr, sha, act.jira_link))
            links.append(f"[{c['author'] or c.get('login', '')}]({_url(key)}?focusedCommentId={c['id']})")
            verdict = ANSWER
        else:
            v = {
                **v,
                "why": skipped.get(n)
                or (
                    f"правка не легла (сборка/проверки): {v.get('task', '')}"
                    if n in done
                    else v.get("why") or v.get("task", "")
                ),
            }
            _human(ctx, key, c, v)
            verdict = HUMAN
        counts[verdict] += 1
        ctx.ledger.audit(
            f"jira_comments.{verdict}",
            key,
            "dry" if ctx.dry_run else "ok",
            f"#{c['id']} work {str(v.get('why') or '')[:80]}",
            run_id=ctx.run_id,
        )
    if links:
        ctx.report({"id": key, "web_url": _url(key)}, f"ответил на комментарии: {', '.join(links)}")
    return {"ticket": key, **counts}


@registry.agent("jira_comments.report")
def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(
        f"jira_comments готово: тикетов={len(results)} ответов={sum(r[ANSWER] for r in results)} "
        f"тебе={sum(r[HUMAN] for r in results)}"
    )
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
