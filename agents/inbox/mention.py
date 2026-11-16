"""inbox/mention — упоминания меня другими людьми в Mattermost (часть юзкейса чат, пайплайн chat).

«@anatoly.kabakov надо сравнивать последнюю строку» в чужом треде (adcu-smoke-test-deploy!33) раньше ждало,
пока я сам увижу. Теперь чат реагирует, если явно может помочь, — в нужной сессии:
1. каталог моих сессий собирает код (открытые MR, тикеты в работе) — модель выбирает строку, а не ищет;
2. маршрут — короткий ход без сессии (JSON): помогу ли и в какой сессии. Не уверен — молчу (help=false);
3. триаж — ход в найденной сессии (её контекст: что решали, ветка, беги), как комментарии Jira:
   answer — ответ в тред; work — правка в моём MR или работа на чтение (беги, CI) → очередь work, итог в тред;
   human — нужен я (решение, новая задача, чужой MR) → «❗ к тебе»; ignore — тишина.
Без подтверждений: правка — только в моих MR, через сборку (как правки по ревью); новых тикетов по чужой
просьбе не заводим (human). chat.mentions: off | answer (без work) | all.
"""

from __future__ import annotations

import os

from .. import prompts, work
from ..taskctx import READER, engine, lockdir, open_task_session, parent_ticket, save_session, session_key, workspace
from . import core, queue

WORK_KIND = "mm.mention.work"
_MR_KEYS = ("id", "project", "branch", "target", "title", "web_url", "mine", "sha")


def mode(ctx) -> str:
    m = str(ctx.settings.get("chat.mentions", "all") or "off").lower()
    return m if m in ("off", "answer", "all") else "off"


def poll(ctx) -> list[dict]:
    """Упоминания меня другими — свежие, ещё не разобранные (не больше chat.mentions_per_run за тик)."""
    mm = ctx.services.mattermost
    if mode(ctx) == "off" or not hasattr(mm, "poll_mentions_of_me"):
        return []
    try:
        msgs = mm.poll_mentions_of_me(limit=20,
                                      max_age_s=int(ctx.settings.get("chat.mentions_max_age_h", 6)) * 3600)
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"chat: упоминания не прочитаны ({type(e).__name__})")
        return []
    fresh = [{**m, "from_other": True} for m in msgs if not core.seen(ctx, "chat", m["post_id"])]
    return fresh[: int(ctx.settings.get("chat.mentions_per_run", 2))]


def catalog(ctx) -> tuple[str, dict]:
    """Мои сессии строками для выбора моделью: mr:<id> — открытые MR, task:<KEY> — тикеты в работе."""
    index, lines = {}, []
    gl = ctx.services.gitlab
    try:
        mrs = [m for m in (gl.open_mrs() if gl is not None else []) if m.get("mine", True)]
    except Exception:  # noqa: BLE001
        mrs = []
    for m in mrs:
        t = parent_ticket(m)
        index[f"mr:{m['id']}"] = {"mr": {k: m[k] for k in _MR_KEYS if k in m}, "ticket": t}
        lines.append(f"- mr:{m['id']} — {m.get('title', '')[:90]} (ветка {m.get('branch', '')}"
                     + (f", тикет {t}" if t else "") + ")")
    jira = ctx.services.jira
    try:
        rows = jira.search("assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC", limit=30) \
            if hasattr(jira, "search") else []
    except Exception:  # noqa: BLE001
        rows = []
    for r in rows:
        key = r.get("key") or r.get("id") or ""
        if key and f"task:{key}" not in index:
            index[f"task:{key}"] = {"mr": None, "ticket": key}
            lines.append(f"- task:{key} — {str(r.get('summary') or '')[:90]} [{r.get('status', '')}]")
    return "\n".join(lines) or "(сессий нет)", index


def _link(ctx, msg) -> str:
    mm = ctx.services.mattermost
    url = mm.permalink(msg["post_id"]) if hasattr(mm, "permalink") else ""
    return f"[{msg.get('author', '?')} в треде]({url})" if url else f"{msg.get('author', '?')} в треде"


def answered(ctx, msg) -> bool:
    """В треде после упоминания есть мой пост (сам или ассистент под моим аккаунтом)."""
    mm = ctx.services.mattermost
    try:
        posts = mm.thread(msg.get("root_id") or msg["post_id"]) if hasattr(mm, "thread") else []
        me = getattr(mm.me(), "username", "") if hasattr(mm, "me") else ""
    except Exception:  # noqa: BLE001 — не узнали — решит модель
        return False
    t0 = next((p.get("at", 0) for p in posts if p["post_id"] == msg["post_id"]), None)
    return t0 is not None and bool(me) and any(p.get("at", 0) > t0 and p.get("author") == me for p in posts)


def handle(ctx, msg, query: str, thread: str) -> dict:
    """Маршрут → триаж в сессии → ответ / задание work / «к тебе» / тишина. Сообщение помечается всегда
    (кроме сбоя разбора — повтор следующим тиком через chat_attempts)."""
    from .mm import _send, thread_key

    if answered(ctx, msg):  # после упоминания в треде уже писал я или ассистент — второй ответ не нужен
        ctx.log.info(f"chat: упоминание {msg['post_id']} от {msg.get('author')} — в треде уже ответили")
        core.mark(ctx, "chat", msg["post_id"])
        return {"post": msg["post_id"], "mention": "answered"}
    eng = engine(ctx, "chat")
    cat, index = catalog(ctx)
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    route, _ = eng.run_json(
        prompts.render("chat.mention_route", who=msg.get("author", "?"), thread=thread, query=query, sessions=cat),
        cwd=workspace(ctx), agent=READER, stream_path=os.path.join(tracedir, f"oc-mention-route-{ctx.run_id}.jsonl"))
    if not isinstance(route, dict) or "help" not in route:
        raise RuntimeError("маршрут упоминания не разобран (нет help в JSON)")
    if not route.get("help"):
        ctx.log.info(f"chat: упоминание {msg['post_id']} от {msg.get('author')} — молчу: {route.get('why', '')}"[:300])
        ctx.ledger.audit("chat.mention", msg["post_id"], "skip", str(route.get("why") or "")[:80], run_id=ctx.run_id)
        core.mark(ctx, "chat", msg["post_id"])
        return {"post": msg["post_id"], "mention": "skip"}
    target = index.get(str(route.get("session") or "").strip()) or {"mr": None, "ticket": ""}
    mr, ticket = target["mr"], target["ticket"]
    skey = session_key(mr=mr, ticket=ticket) if (mr or ticket) else thread_key(msg)
    from ...core.slots import session_chain

    with session_chain(skey, lockdir(ctx)):
        if mr or ticket:
            sid, prefix = open_task_session(ctx, skey, ticket, mr, "mention-ctx", eng=eng)
        else:
            sid, prefix = ctx.ledger.get_state(skey, "") or "", ""
        where = f"MR {mr['id']} «{mr.get('title', '')}» (ветка {mr.get('branch', '')})" if mr else \
            (f"задача {ticket}" if ticket else "без сессии задачи")
        data, sid = work.turn(ctx, eng, prompts.render(
            "chat.mention_triage", context=prefix, who=msg.get("author", "?"), where=where, thread=thread,
            query=query, can_work="" if mode(ctx) == "all" else prompts.text("chat.mention_no_work").strip() + "\n"),
            sid, READER, "mention")
        if sid and not ctx.dry_run:
            save_session(ctx, skey, sid, "mention", eng)
    if data is None or data.get("verdict") not in ("answer", "work", "human", "ignore"):
        raise RuntimeError("триаж упоминания не разобран")
    verdict = data["verdict"]
    reply, task, fix = str(data.get("reply") or "").strip(), str(data.get("task") or "").strip(), data.get("kind") == "fix"
    if verdict == "answer" and not reply or verdict == "work" and not task:
        verdict = "human"
    if verdict == "work" and (mode(ctx) != "all" or fix and not mr):  # правка — только в моём MR из каталога
        verdict = "human"
    if verdict == "answer":
        _send(ctx, msg, reply)
    elif verdict == "work":
        queue.enqueue(ctx, WORK_KIND, msg["post_id"], {
            "msg": {k: msg.get(k) for k in ("post_id", "channel_id", "root_id", "author", "text")},
            "skey": skey, "ticket": ticket, "mr": mr if fix else None, "task": task})
    elif verdict == "human":
        core.to_human(ctx, "упоминание", _link(ctx, msg), str(data.get("why") or query)[:160],
                      once=f"mention:{msg['post_id']}")
    ctx.ledger.audit(f"chat.mention.{verdict}", msg["post_id"], "dry" if ctx.dry_run else "ok",
                     f"{skey} {str(data.get('why') or '')[:60]}", run_id=ctx.run_id)
    core.mark(ctx, "chat", msg["post_id"])
    return {"post": msg["post_id"], "mention": verdict, "session": skey}


@queue.handler(WORK_KIND)
def run_work(ctx, p) -> dict:
    """Задание из упоминания: правка в моём MR (сборка, push — work.execute) или работа на чтение — в сессии,
    где его решили; итог — в тред упоминания. Не легло — «❗ к тебе». Сорвался ход — исключение (повтор)."""
    from ...core.slots import session_chain
    from .mm import _send

    msg, mr, ticket, skey = p["msg"], p.get("mr"), p.get("ticket", ""), p["skey"]
    eng = engine(ctx, "chat")
    with session_chain(skey, lockdir(ctx)):
        if mr or ticket:
            sid, prefix = open_task_session(ctx, skey, ticket, mr, "mention-ctx", eng=eng)
        else:
            sid, prefix = ctx.ledger.get_state(skey, "") or "", ""

        def prompt_for(repo):
            where = (prompts.render("jira_comments.work_mr", mr=mr["id"], repo=repo,
                                    rules=prompts.text("gitlab_comments.fix_rules"))
                     if repo is not None else prompts.text("jira_comments.work_read"))
            return prefix + prompts.render("jira_comments.work", ticket=ticket or (mr or {}).get("id", "из треда"),
                                           where=where, tasks=f"#1 {p['task']}")

        def message_for(done):
            return "fix: " + "; ".join(d["summary"] for d in done.values())[:200] + f" (по просьбе {msg.get('author')})"

        done, skipped, sha, pushed, sid, bad = work.execute(ctx, eng, sid, mr, prompt_for, "mentionwork",
                                                            message_for, ns=[1])
        if sid and not ctx.dry_run:
            save_session(ctx, skey, sid, "mentionwork", eng)
    if bad:
        raise RuntimeError("ход работы по упоминанию не разобран — повторю")
    if 1 in done and (not mr or pushed):
        d = done[1]
        text = f"Сделал: {d['summary'].rstrip('.')}."
        if mr and sha:
            text += f" Коммит `{sha}` в [{mr['id'].rsplit('/', 1)[-1]}]({mr.get('web_url', '')})."
        if d["result"]:
            text += "\n\n" + d["result"].strip()
        _send(ctx, msg, text)
        return {"post": msg["post_id"], "done": True, "sha": sha}
    why = skipped.get(1) or ("правка не легла (сборка/проверки)" if 1 in done else "не сделал")
    core.to_human(ctx, "упоминание", _link(ctx, msg), f"{p['task'][:100]} — {why}",
                  once=f"mention-work:{msg['post_id']}")
    return {"post": msg["post_id"], "done": False, "why": why}

