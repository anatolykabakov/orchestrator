"""agents/jira/comments — комментарии людей в моих тикетах Jira (пайплайн jira_comments), как треды ревью в MR (gitlab_comments).

Поток: poll (мои открытые тикеты, wake / полный обход) → ticket_one: triage → работа в очередь → ответы → дедуп.
Вердикты: answer — ответ комментарием (упоминание автора [~login], видимая подпись ИИ — тега в Jira нет);
work — понятно, ЧТО сделать: задание в очередь work (inbox/queue → agents/work.execute: правка в моём MR задачи
через work.land или работа на чтение), итог — «Сделал: …» в тикет, не вышло — «❗ к тебе»; human — «❗ к тебе»:
решение, сроки, спор, неясно что делать; ignore — информационное.

Правила — в порядке проверки:
* берём комментарии людей после последнего ответа ИИ: не роботы (GitLab Robot), не служебные (orc-backlog), не старше
  jira_comments.max_age_days, не jc_seen; мои — только без подписи ИИ;
* лок сессии задачи на весь тикет: занята task.run — тикет снова в wake, не висим на локе;
* триаж — orc-reader в сессии задачи, только чтение; ответ не разобран — без дедупа, повтор следующим прогоном;
* рамки автономии — после триажа (act.policy): fix только в мой открытый MR задачи, иначе работа на чтение;
* не больше jira_comments.max_works заданий за тикет, остальные — jc_later, следующим прогоном;
* ответ в тикет — раз на комментарий (mark jira_reply): повтор после сбоя не дублирует;
* дедуп — jc_seen по id комментария; вся пачка сначала jc_later — сбой на середине не теряет хвост;
* dry — ответы и «❗ к тебе» в лог, сессия в ledger не пишется.
"""

from __future__ import annotations

import collections
import re
import time

from orchestrator.core.errors import SkipItem
from orchestrator.core.services import identity
from orchestrator.core.services.disclosure import role_of
from orchestrator.agents.shared import prompts, land
from orchestrator.agents.shared.session import READER, lockdir, open_task_session, save_session, session_key
from orchestrator.agents.shared import act, inbox, status
from orchestrator.agents.shared.inbox import ANSWER, HUMAN, IGNORE, WORK
from orchestrator.agents.shared.ticket_mrs import my_tickets

_ROBOT = re.compile(r"GitLab Robot|gitlab-integration|mentioned this issue in", re.I)
_SERVICE = re.compile(r"orc-backlog", re.I)


def url(key: str) -> str:
    return f"{identity.jira_url().rstrip('/')}/browse/{key}"


def pending(ctx, comments: list[dict], me: str) -> list[dict]:
    """Комментарии людей, ждущие ответа: после последнего ответа ассистента, свежие, не помеченные."""
    # окно — 30 дней: неотвеченный комментарий (после моего / ассистента ответа) не пропадает, если его не разобрали
    # в первые дни (ADAS-51478: план Даниила от 09.11 так и не разобран при окне 3 дня)
    max_age = float(ctx.settings.get("jira_comments.max_age_days", 30)) * 86400
    last_ai = max((i for i, c in enumerate(comments) if role_of(c.get("body", ""))), default=-1)
    out = []
    # после последнего ответа ИИ — плюс отложенные (сверх max_works): ответ в том же прогоне сдвигал last_ai,
    # и отложенные навсегда выпадали (ревью кода, H8)
    for i, c in enumerate(comments):
        if i <= last_ai and not inbox.seen(ctx, "jc_later", c.get("id", "")):
            continue
        body = c.get("body") or ""
        if role_of(body) or _ROBOT.search(f"{c.get('author', '')} {c.get('login', '')} {body[:200]}"):
            continue
        if _SERVICE.search(body[:200]) or not body.strip():
            continue
        if c.get("at") and time.time() - float(c["at"]) > max_age:
            continue
        if inbox.seen(ctx, "jc_seen", c.get("id", "")):
            continue
        out.append({**c, "mine": c.get("login") == me})
    return out


def poll(ctx, _params):
    jira = ctx.services.jira
    from orchestrator.agents.events import wake

    g = wake.gate(ctx, "jira-comments")  # полный обход раз в 2 ч; между ними — тикеты, обновлённые с прошлого
    if g is None:
        return []
    full, keys = g
    me = identity.login()
    out = []
    for t in my_tickets(ctx):
        key = t.get("id") or t.get("key")
        if not full and key not in keys:
            continue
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
    from orchestrator.core.services.bags.passports import (
        BAG as _BAG,
        passports as _bag_passports,
        prefetch as _prefetch_bags,
    )

    text = " ".join(c.get("body") or "" for c in comments)
    if not _BAG.search(text):
        return ""
    got = _bag_passports(ctx, _prefetch_bags(ctx, {"key": "", "summary": "", "description": text, "comments": []}))
    return prompts.block(prompts.render("jira_comments.passports", passports=got)) if got else ""


def _ticket_mrs(ctx, key: str) -> list[dict]:
    """Мои открытые MR задачи (по ключу в заголовке/ветке) — куда можно класть правки."""
    gl = ctx.services.gitlab
    out = []
    for m in gl.mrs_for_ticket(key):
        full = gl.get_mr(m["id"])
        if full and full.get("mine"):
            out.append(full)
    return out


def _decide(ctx, v: dict, c: dict, by_mr: dict) -> dict:
    """Вердикт триажа → общая схема agents/shared/act (normalize + policy: мой MR, рамки автономии) → обратно в вердикты
    jira_comments (answer / work / human / ignore). Словарь модели — общий (act.VERDICTS: fix / read …)."""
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


def wake_rest(ctx, items) -> None:
    from orchestrator.agents.events import wake

    for it in items:
        wake.poke(ctx, "jira-comments", it["key"])


def handle_one(ctx, item):
    """Под локом сессии задачи: триаж комментариев не вклинивается в чужую цепочку ходов (аудит ponytail)."""
    from orchestrator.agents.events import wake
    from orchestrator.core.slots import session_busy, session_chain

    skey = session_key(ticket=item["key"])
    if session_busy(skey, lockdir(ctx)):
        # 27.11 (ревью): в сессии задачи идёт task.run (часами) — не висеть на её локе, держа слот и job-лок;
        # разбудить тикет на следующий прогон
        wake.poke(ctx, "jira-comments", item["key"])
        raise SkipItem(f"{item['key']}: сессия задачи занята — разберу после неё")
    with session_chain(skey, lockdir(ctx)):
        return ticket_one(ctx, item)


def ticket_one(ctx, item) -> dict:
    """Комментарии одного тикета: триаж → работа в очередь → ответы / «❗ к тебе» → дедуп. Правила — в шапке модуля."""
    key, comments = item["key"], item["comments"]
    eng = ctx.services.engine
    skey, _ = inbox.session_for(key, None, "")
    mrs = _ticket_mrs(ctx, key)
    verdicts, sid = triage(ctx, item, mrs, skey, eng)

    later = _queue_works(ctx, key, comments, verdicts, {m["id"]: m for m in mrs})
    # 27.11 (ревью): ответ на #1 прошёл, на #2 упал (Jira 502) — #2 оказывался до последнего ответа ИИ и выпадал
    # навсегда. Вся пачка — «отложенные» до разбора; разобранные отсекает jc_seen.
    inbox.mark(ctx, "jc_later", *[c["id"] for c in comments])
    counts, links = _settle(ctx, key, comments, verdicts, later)
    if links:
        ctx.report({"id": key, "web_url": url(key)}, f"ответил на комментарии: {', '.join(links)}")
    if sid and not ctx.dry_run:
        save_session(ctx, skey, sid, "jiracomments", eng)
    status_ = "triaged" if not later else "partial"
    ctx.log.info(
        f"jira {key}: {status_} answer={counts[ANSWER]} work={counts[WORK]} (в очередь) human={counts[HUMAN]} "
        f"ignore={counts[IGNORE]} отложено={len(later)}"
    )
    return {"ticket": key, "status": status_, **counts}


def triage(ctx, item, mrs, skey, eng) -> tuple[dict[int, dict], str]:
    """Ход reader в сессии задачи → ({n: вердикт answer / work / human / ignore после рамок автономии}, сессия).
    Ответ модели не разобран — SkipItem без дедупа, тикет снова в wake."""
    key, comments = item["key"], item["comments"]
    sid, prefix = open_task_session(ctx, skey, key, None, "jira-ctx", eng=eng)
    mrs_txt = "\n".join(f"- {m['id']} «{m.get('title', '')}» (ветка {m.get('branch', '')})" for m in mrs) or "(нет)"
    prompt = prompts.render(
        "jira_comments.triage",
        context=prefix,
        ticket=key,
        title=item.get("title", ""),
        url=url(key),
        comments=_render(comments),
        mrs=mrs_txt,
        passports=_new_bag_passports(ctx, comments),
    )
    data, sid = land.turn(ctx, eng, prompt, sid, READER, "jiracomments")
    if data is None or "items" not in data:
        from orchestrator.agents.events import wake

        wake.poke(ctx, "jira-comments", key)  # «повторю» — следующим прогоном, а не через полный обход (до 2 ч)
        raise SkipItem(f"{key}: ответ модели не разобран — повторю")  # не помечаем: следующий прогон
    by_mr = {m["id"]: m for m in mrs}
    return {
        n: _decide(ctx, v, comments[n - 1], by_mr) for n, v in inbox.by_n(data).items() if 1 <= n <= len(comments)
    }, sid


def _queue_works(ctx, key, comments, verdicts, by_mr) -> set[int]:
    """work — в очередь work по группам (один MR или на чтение), не больше jira_comments.max_works за тикет
    → номера отложенных до следующего прогона. Работа по чужим комментариям с notify — строкой мне."""
    works = [(n, verdicts[n]) for n in sorted(verdicts) if verdicts[n].get("verdict") == WORK and n <= len(comments)]
    later = {n for n, _ in works[inbox.limit(ctx, "jira_comments", "max_works", 3) :]}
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
        ctx.report({"id": key, "web_url": url(key)}, f"взял в работу по комментариям: {', '.join(told)}")
    return later


def _settle(ctx, key, comments, verdicts, later) -> tuple[dict, list[str]]:
    """По каждому комментарию: answer — ответ в тикет, human — «❗ к тебе», work — уже в очереди; аудит и jc_seen.
    Отложенные — только метка jc_later. → (счётчики по вердиктам, ссылки на отвеченные)."""
    counts = {ANSWER: 0, WORK: 0, HUMAN: 0, IGNORE: 0}
    links = []
    for n, c in enumerate(comments, 1):
        v = verdicts.get(n) or {"verdict": HUMAN, "why": "триаж не ответил"}
        verdict = v.get("verdict") if v.get("verdict") in counts else HUMAN
        if n in later:  # сверх лимита — следующий прогон: метка «отложен», чтобы его не отсекло ответом ИИ
            inbox.mark(ctx, "jc_later", c["id"])
            continue
        reply = str(v.get("reply") or "").strip()
        if verdict == ANSWER and not reply:
            verdict = HUMAN
        who = c["author"] or c.get("login", "")
        if verdict == ANSWER:
            answer(ctx, key, c, reply)
            links.append(f"[{who}]({url(key)}?focusedCommentId={c['id']})")
        elif verdict == HUMAN:
            to_human(ctx, key, c, v)
        counts[verdict] += 1
        ctx.ledger.audit(
            f"jira_comments.{verdict}",
            key,
            "dry" if ctx.dry_run else "ok",
            f"#{c['id']} {str(v.get('why') or '')[:80]}",
            run_id=ctx.run_id,
        )
        inbox.mark(ctx, "jc_seen", c["id"])  # work — в очереди: комментарий обработан, poll его больше не берёт
    return counts, links


def answer(ctx, key, c, reply) -> None:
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


def to_human(ctx, key, c, v) -> None:
    """«❗ к тебе» по комментарию: ссылка на него и причина (или начало текста)."""
    who = c["author"] or c.get("login", "")
    inbox.to_human(
        ctx,
        {"id": key, "web_url": url(key)},
        f"[коммент {who}]({url(key)}?focusedCommentId={c['id']})",
        str(v.get("why") or c["body"])[:120],
        once=f"jc:{c['id']}",
    )


def _queue_work(ctx, key, ws, comments, mr) -> None:
    """Пункты work одной группы (один MR или на чтение) → общий исполнитель (agents/shared/act.run_work); итог — ответом
    на каждый комментарий в тикете."""
    items = [
        {"n": n, "task": v.get("task") or v.get("why") or "", "to": status.jira(key, comments[n - 1])} for n, v in ws
    ]
    act.queue_work(
        ctx,
        f"{key}#{','.join(str(comments[n - 1]['id']) for n, _ in ws)}",
        items,
        skey=session_key(ticket=key),
        ticket=key,
        mr=mr,
        label=key,
    )


def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(
        f"jira_comments готово: тикетов={len(results)} ответов={sum(r[ANSWER] for r in results)} "
        f"тебе={sum(r[HUMAN] for r in results)} | "
        + " ".join(f"{k}={v}" for k, v in collections.Counter(r.get("status", "?") for r in results).items())
    )
    return {"tickets": len(results), "details": results}
