"""inbox/mention — упоминания меня другими людьми в Mattermost (часть юзкейса чат, пайплайн chat).

«@anatoly.kabakov надо сравнивать последнюю строку» в чужом треде (adcu-smoke-test-deploy!33) раньше ждало,
пока я сам увижу. Теперь чат реагирует, если явно может помочь, — в сессии нужной работы:
1. в треде после упоминания уже писал я (или ассистент) — молчим без модели;
2. помогу ли — короткий ход по каталогу сессий (inbox/sessions.route); сессию берёт код, если ссылка есть в
   сообщении/треде или тред привязан (sessions.resolve), иначе — из ответа модели; не уверен — молчу;
3. решение — ход в сессии (её контекст: что решали, ветка, беги); что разрешено другому — inbox/act.policy:
   answer — в тред; fix — правка в моём MR (очередь work, сборка, push, «Сделал: … коммит» в тред);
   read — работа на чтение (беги, CI) → итог в тред; task — задача по моему тикету (пайплайн task, итог в тред);
   human — «❗ к тебе»; ignore — тишина. Сессия занята задачей — ход в её форке (не ждём часами).
chat.mentions: off | answer (без fix/read/task) | all.
"""

from __future__ import annotations

import os

from ...core.slots import session_busy, session_chain
from ...services import cards
from .. import prompts, work
from ..taskctx import READER, engine, lockdir, open_task_session, save_session, workspace
from . import act, core, queue, sessions

WORK_KIND = "mm.mention.work"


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


def thread_posts(ctx, msg) -> list[dict]:
    mm = ctx.services.mattermost
    try:
        return mm.thread(msg.get("root_id") or msg["post_id"]) if hasattr(mm, "thread") else []
    except Exception:  # noqa: BLE001
        return []


def answered(ctx, msg, posts: list[dict] | None = None) -> bool:
    """В треде после упоминания есть мой пост (сам или ассистент под моим аккаунтом)."""
    mm = ctx.services.mattermost
    posts = thread_posts(ctx, msg) if posts is None else posts
    try:
        me = getattr(mm.me(), "username", "") if hasattr(mm, "me") else ""
    except Exception:  # noqa: BLE001 — не узнали — решит модель
        return False
    t0 = next((p.get("at", 0) for p in posts if p["post_id"] == msg["post_id"]), None)
    return t0 is not None and bool(me) and any(p.get("at", 0) > t0 and p.get("author") == me for p in posts)


def _link(ctx, msg) -> str:
    mm = ctx.services.mattermost
    url = mm.permalink(msg["post_id"]) if hasattr(mm, "permalink") else ""
    return f"[{msg.get('author', '?')} в треде]({url})" if url else f"{msg.get('author', '?')} в треде"


def session_turn(ctx, eng, tgt: dict, prompt_fn, tag: str):
    """Ход-решение (JSON) в ФОРКЕ сессии цели: видит историю работы, основную сессию не засоряет (она — для
    действий). Холодная сессия задачи — сначала восстановление контекста (под локом цепочки), если не занята.
    → (data, sid форка)."""
    skey, mr, ticket = tgt["skey"], tgt["mr"], tgt["ticket"]
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    sid, prefix = ctx.ledger.get_state(skey, "") or "", ""
    if not sid and (mr or ticket) and not session_busy(skey, lockdir(ctx)):
        with session_chain(skey, lockdir(ctx)):
            sid, prefix = open_task_session(ctx, skey, ticket, mr, "mention-ctx", eng=eng)
    data, fsid = eng.run_json(prompt_fn(prefix), cwd=workspace(ctx), resume=sid, agent=READER,
                              stream_path=os.path.join(tracedir, f"oc-{tag}-{ctx.run_id}.jsonl"),
                              **({"fork": True} if sid else {}))
    return (data if isinstance(data, dict) else None), fsid


def handle(ctx, msg, query: str, thread: str) -> dict:
    """Помогу ли → сессия → решение в ней → исполнитель. Сбой разбора — исключение (повтор, потом пометка)."""
    from .mm import _send, queue_task

    posts = thread_posts(ctx, msg)
    if answered(ctx, msg, posts):  # после упоминания в треде уже писал я или ассистент — второй ответ не нужен
        ctx.log.info(f"chat: упоминание {msg['post_id']} от {msg.get('author')} — в треде уже ответили")
        core.mark(ctx, "chat", msg["post_id"])
        return {"post": msg["post_id"], "mention": "answered"}
    eng = engine(ctx, "chat")
    cat, index = sessions.catalog(ctx)
    route = sessions.route(ctx, eng, who=msg.get("author", "?"), thread=thread, query=query, cat=cat, owner=False)
    if not route.get("help"):
        ctx.log.info(f"chat: упоминание {msg['post_id']} от {msg.get('author')} — молчу: {route.get('why', '')}"[:300])
        ctx.ledger.audit("chat.mention", msg["post_id"], "skip", str(route.get("why") or "")[:80], run_id=ctx.run_id)
        core.mark(ctx, "chat", msg["post_id"])
        return {"post": msg["post_id"], "mention": "skip"}
    key = sessions.resolve(ctx, msg, posts, index) or str(route.get("session") or "").strip()
    tgt = sessions.target(index, key, msg)
    mr, ticket = tgt["mr"], tgt["ticket"]
    where = f"MR {mr['id']} «{mr.get('title', '')}» (ветка {mr.get('branch', '')})" if mr else \
        (f"задача {ticket}" if ticket else "без сессии задачи")
    can_work = mode(ctx) == "all"
    data, _ = session_turn(ctx, eng, tgt, lambda prefix: prompts.render(
        "chat.mention_triage", context=prefix, who=msg.get("author", "?"), where=where, thread=thread, query=query,
        can_work="" if can_work else prompts.text("chat.mention_no_work").strip() + "\n"), "mention")
    d = act.normalize(data or {})
    if not d["verdict"]:
        raise RuntimeError("решение по упоминанию не разобрано")
    d = act.policy(ctx, d, owner=False, mr=mr, ticket=ticket, can_work=can_work)
    v = d["verdict"]
    root = msg.get("root_id") or msg["post_id"]
    if v == "answer":
        _send(ctx, msg, d["reply"])
        sessions.remember_thread(ctx, root, session=tgt["key"])
    elif v in ("fix", "read"):
        queue.enqueue(ctx, WORK_KIND, msg["post_id"], {
            "msg": {k: msg.get(k) for k in ("post_id", "channel_id", "root_id", "author", "text")},
            "skey": tgt["skey"], "ticket": ticket, "mr": mr if v == "fix" else None, "task": d["task"]})
        sessions.remember_thread(ctx, root, session=tgt["key"])
    elif v == "task":
        request = f"{_link(ctx, msg)} просит: {d['task']}"
        if queue_task(ctx, msg, ticket, request):
            _send(ctx, msg, f"взял в {ticket} — сделаю в задаче, MR пришлю сюда")
        sessions.remember_thread(ctx, root, session=tgt["key"])
    elif v == "human":
        core.to_human(ctx, "упоминание", _link(ctx, msg), (d["why"] or query)[:160], once=f"mention:{msg['post_id']}")
    if d.get("notify") and v in ("fix", "read", "task"):  # рамки автономии: сделал сам — строка мне
        ctx.report("упоминание", f"по просьбе {msg.get('author', '?')} ({_link(ctx, msg)}): {v} — {d['task'][:120]}")
    ctx.ledger.audit(f"chat.mention.{v}", msg["post_id"], "dry" if ctx.dry_run else "ok",
                     f"{tgt['skey']} {d['why'][:60]}", run_id=ctx.run_id)
    if v != "ignore":  # тред по моей работе — дальше слежу за ним (inbox/follow)
        from . import follow

        follow.follow(ctx, root, cards.unit(mr, ticket), msg.get("channel_id", ""))
    cards.event(ctx.ledger, cards.unit(mr, ticket), "MM", f"{msg.get('author', '?')}: {query[:160]} → {v}"
                + (f": {d['task'][:80]}" if d["task"] and v != "answer" else ""),
                ctx.services.mattermost.permalink(msg["post_id"]) if hasattr(ctx.services.mattermost, "permalink")
                else "", dry=ctx.dry_run)
    core.mark(ctx, "chat", msg["post_id"])
    return {"post": msg["post_id"], "mention": v, "session": tgt["skey"]}


@queue.handler(WORK_KIND)
def run_work(ctx, p) -> dict:
    """Задание из упоминания: правка в моём MR (сборка, push — work.execute) или работа на чтение — в сессии,
    где его решили; итог — в тред упоминания. Не легло — «❗ к тебе». Сорвался ход — исключение (повтор)."""
    from .mm import _send

    msg, mr, ticket, skey = p.get("msg") or {}, p.get("mr"), p.get("ticket", ""), p["skey"]
    gl_to = p.get("gl")  # правка по «@qwen» в треде MR — итог ответом туда же

    def reply(text: str) -> None:
        if gl_to:
            gl = ctx.services.gitlab
            ctx.effect("gitlab_chat reply", f"{gl_to['mr']}#{gl_to['thread']}",
                       lambda: gl.reply_thread(gl_to["mr"], gl_to["thread"],
                                               text + "\n\n" + getattr(gl, "AGENT_MARK", ""), role="chat"),
                       audit="gitlab_chat.reply", detail=text[:60])
        else:
            _send(ctx, msg, text)

    def where() -> str:
        return f"[тред {gl_to['mr']}]({(mr or {}).get('web_url', '')})" if gl_to else _link(ctx, msg)
    eng = engine(ctx, "chat")
    with session_chain(skey, lockdir(ctx)):
        if mr or ticket:
            sid, prefix = open_task_session(ctx, skey, ticket, mr, "mention-ctx", eng=eng)
        else:
            sid, prefix = ctx.ledger.get_state(skey, "") or "", ""
        label = ticket or (mr or {}).get("id", "из треда")

        def message_for(done):
            who = msg.get("author") or "владельца"
            return "fix: " + "; ".join(d["summary"] for d in done.values())[:200] + f" (по просьбе {who})"

        done, skipped, sha, pushed, sid, bad = work.execute(
            ctx, eng, sid, mr, lambda repo: act.work_prompt(prefix, label, mr, f"#1 {p['task']}", repo),
            "mentionwork", message_for, ns=[1])
        if sid and not ctx.dry_run:
            save_session(ctx, skey, sid, "mentionwork", eng)
    if bad:
        raise RuntimeError("ход работы по упоминанию не разобран — повторю")
    tag = msg.get("post_id") or f"{gl_to['mr']}#{gl_to['thread']}"
    if 1 in done and (not mr or pushed):
        reply(act.done_text(done[1], mr, sha, act.md_link))
        cards.event(ctx.ledger, cards.unit(mr, ticket), "правка" if mr else "разбор",
                    f"по просьбе {msg.get('author') or 'владельца'}: {done[1]['summary'][:120]}"
                    + (f" (коммит {sha[:9]})" if sha else ""), (mr or {}).get("web_url", ""), dry=ctx.dry_run)
        return {"post": tag, "done": True, "sha": sha}
    why = skipped.get(1) or ("правка не легла (сборка/проверки)" if 1 in done else "не сделал")
    core.to_human(ctx, "упоминание" if not gl_to else "правка из треда MR", where(), f"{p['task'][:100]} — {why}",
                  once=f"mention-work:{tag}")
    return {"post": tag, "done": False, "why": why}
