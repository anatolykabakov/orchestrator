"""agents/chat/mention — обращения ко мне других людей в Mattermost: упоминания и личные сообщения (юзкейс чат).

Личка: серия сообщений собеседника после моего последнего ответа — один запрос; ответ — обычным сообщением в
личку; сессия беседы — одна на личку. Дальше тот же путь, что у упоминания.

«@anatoly.kabakov надо сравнивать последнюю строку» в чужом треде (adcu-smoke-test-deploy!33) раньше ждало,
пока я сам увижу. Теперь чат реагирует, если явно может помочь, — в сессии нужной работы:
1. в треде после упоминания уже писал я (или ассистент) — молчим без модели;
2. помогу ли — короткий ход по каталогу сессий (agents/chat/sessions.route); сессию берёт код, если ссылка есть в
   сообщении/треде или тред привязан (sessions.resolve), иначе — из ответа модели; не уверен — молчу;
3. решение — ход в сессии (её контекст: что решали, ветка, беги); что разрешено другому — agents/shared/act.policy:
   answer — в тред; fix — правка в моём MR (очередь work, сборка, push, «Сделал: … коммит» в тред);
   read — работа на чтение (беги, CI) → итог в тред; task — задача по моему тикету (пайплайн task, итог в тред);
   human — «❗ к тебе»; ignore — тишина. Сессия занята задачей — ход в её форке (не ждём часами).
chat.mentions: off | answer (без fix/read/task) | all.
"""

from __future__ import annotations

import os

from orchestrator.core.slots import session_busy, session_chain
from orchestrator.core.services import units
from orchestrator.agents.shared import prompts
from orchestrator.agents.shared.session import READER, lockdir, workspace
from orchestrator.agents.shared import act, inbox, status
from orchestrator.agents.chat import sessions


def mode(ctx) -> str:
    m = str(ctx.settings.get("chat.mentions", "all") or "off").lower()
    return m if m in ("off", "answer", "all") else "off"


def poll(ctx) -> list[dict]:
    """Обращения ко мне других людей — упоминания в каналах и личные сообщения (chat.dms) — свежие, ещё не
    разобранные; не больше chat.mentions_per_run за тик (после моих @qwen)."""
    mm = ctx.services.mattermost
    if mode(ctx) == "off":
        return []
    max_age = int(ctx.settings.get("chat.mentions_max_age_h", 6)) * 3600
    msgs = []
    for name, on, kw in (
        ("poll_mentions_of_me", True, {"limit": 20, "max_age_s": max_age}),
        (
            "poll_dms_to_me",
            str(ctx.settings.get("chat.dms", "on")).lower() not in ("off", "false", "0"),
            {"max_age_s": max_age},
        ),
    ):
        if not on:
            continue
        try:
            msgs += getattr(mm, name)(**kw)
        except Exception as e:  # noqa: BLE001
            ctx.log.info(f"chat: {name} не прочитан ({type(e).__name__})")
    fresh = [{**m, "from_other": True} for m in msgs if not inbox.seen(ctx, "chat", m["post_id"])]
    return sorted(fresh, key=lambda m: m.get("ts", 0))[: int(ctx.settings.get("chat.mentions_per_run", 2))]


def thread_posts(ctx, msg) -> list[dict]:
    mm = ctx.services.mattermost
    try:
        return mm.thread(msg.get("root_id") or msg["post_id"]) if not msg.get("dm") else []
    except Exception:  # noqa: BLE001
        return []


def answered(ctx, msg, posts: list[dict] | None = None) -> bool:
    """В треде после упоминания есть мой пост (сам или ассистент под моим аккаунтом)."""
    mm = ctx.services.mattermost
    posts = thread_posts(ctx, msg) if posts is None else posts
    try:
        me = getattr(mm.me(), "username", "")
    except Exception:  # noqa: BLE001 — не узнали — решит модель
        return False
    t0 = next((p.get("at", 0) for p in posts if p["post_id"] == msg["post_id"]), None)
    return t0 is not None and bool(me) and any(p.get("at", 0) > t0 and p.get("author") == me for p in posts)


def session_turn(ctx, eng, tgt: dict, prompt_fn, tag: str):
    """Ход-решение (JSON) в ФОРКЕ сессии цели: видит историю работы, основную сессию не засоряет (она — для
    действий). Холодная сессия задачи — сначала восстановление контекста (под локом цепочки), если не занята.
    → (data, sid форка)."""
    skey, mr, ticket = tgt["skey"], tgt["mr"], tgt["ticket"]
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    sid, prefix = ctx.ledger.get_state(skey, "") or "", ""
    if not sid and (mr or ticket) and not session_busy(skey, lockdir(ctx)):
        with session_chain(skey, lockdir(ctx)):
            sid, prefix = act.open_session(ctx, eng, skey, ticket, mr)
    data, fsid = eng.run_json(
        prompt_fn(prefix),
        cwd=workspace(ctx),
        resume=sid,
        agent=READER,
        stream_path=os.path.join(tracedir, f"oc-{tag}-{ctx.run_id}.jsonl"),
        **({"fork": True} if sid else {}),
    )
    if sid and fsid and fsid != sid:
        eng.delete_session(fsid, workspace(ctx))  # форк решения — одноразовый (ревью 26.11: форки не удалялись)
    return (data if isinstance(data, dict) else None), fsid


def _asks_owner(msg: dict, query: str) -> bool:
    """Вопрос прямо ко мне: личка или @мой_логин в сообщении — и в нём вопрос (?). «спасибо @я», «для сведения @я» —
    не вопрос; упоминание в списке адресатов без вопроса — тоже."""
    from orchestrator.core.services import identity

    text = f"{msg.get('text') or ''}\n{query}"
    login = identity.login()
    direct = bool(msg.get("dm")) or (bool(login) and f"@{login}" in text)
    return direct and "?" in text


def handle(ctx, msg, query: str, thread: str) -> dict:
    """Помогу ли → сессия → решение в ней → исполнитель. Сбой разбора — исключение (повтор, потом пометка)."""
    from orchestrator.agents.chat.mm_base import root_of

    posts = [] if msg.get("dm") else thread_posts(ctx, msg)  # личка: «не ответил» уже проверил опрос
    # после упоминания в треде уже писал я или ассистент — второй ответ не нужен
    if posts and answered(ctx, msg, posts):
        ctx.log.info(f"chat: упоминание {msg['post_id']} от {msg.get('author')} — в треде уже ответили")
        inbox.mark(ctx, "chat", msg["post_id"], *msg.get("ids", []))
        return {"post": msg["post_id"], "mention": "answered"}
    eng = ctx.services.engine
    cat, index = sessions.catalog(ctx)
    if sessions.GITLAB_DOWN in index:  # без списка моих MR решать по старым копиям реп нельзя — следующий тик
        raise sessions.GitlabDown("GitLab не ответил — разберу упоминание, когда вернётся")
    route = sessions.route(ctx, eng, who=msg.get("author", "?"), thread=thread, query=query, cat=cat, owner=False)
    if not route.get("help"):
        return _stay_silent(ctx, msg, query, route)
    status.begin(ctx, status.mm(msg))  # помогу — 👀; строки ниже (say) — одним сообщением в конце (agents/shared/status)
    key = sessions.resolve(ctx, msg, posts, index) or str(route.get("session") or "").strip()
    tgt = sessions.target(index, key, msg)
    mr, ticket = tgt["mr"], tgt["ticket"]
    if mr:
        where = f"MR {mr['id']} «{mr.get('title', '')}» (ветка {mr.get('branch', '')})"
    elif ticket:
        where = f"задача {ticket}"
    else:
        where = "без сессии задачи"
    can_work = mode(ctx) == "all"
    data, _ = session_turn(
        ctx,
        eng,
        tgt,
        lambda prefix: prompts.render(
            "chat.mention_triage",
            context=prefix,
            who=msg.get("author", "?"),
            where=where,
            thread=thread,
            query=query,
            can_work="" if can_work else prompts.text("chat.mention_no_work").strip() + "\n",
        ),
        "mention",
    )
    d = act.normalize(data or {})
    if not d["verdict"]:
        raise RuntimeError("решение по упоминанию не разобрано")
    d = act.policy(ctx, d, owner=False, mr=mr, ticket=ticket, can_work=can_work)
    root = root_of(msg)
    v = _carry_out(ctx, msg, query, d, tgt, index, can_work)
    if d.get("notify") and v in ("fix", "read", "task", "ticket"):  # рамки автономии: сделал сам — строка мне
        ctx.report(
            "упоминание", f"по просьбе {msg.get('author', '?')} ({act.thread_link(ctx, msg)}): {v} — {d['task'][:120]}"
        )
    ctx.ledger.audit(
        f"chat.mention.{v}",
        msg["post_id"],
        "dry" if ctx.dry_run else "ok",
        f"{tgt['skey']} {d['why'][:60]}",
        run_id=ctx.run_id,
    )
    if v != "ignore":  # тред по моей работе — дальше слежу за ним (inbox/follow)
        from orchestrator.agents.follow import threads as follow

        follow.follow(ctx, root, units.unit(mr, ticket), msg.get("channel_id", ""))
    units.event(
        ctx.ledger,
        units.unit(mr, ticket),
        "MM",
        f"{msg.get('author', '?')}: {query[:160]} → {v}"
        + (f": {d['task'][:80]}" if d["task"] and v != "answer" else ""),
        ctx.services.mattermost.permalink(msg["post_id"]),
        dry=ctx.dry_run,
    )
    status.finish(ctx, status.mm(msg), "", quiet=True)  # одно сообщение: ответ / «взял»; нечего — молча (👀 до итога работы)
    inbox.mark(ctx, "chat", msg["post_id"], *msg.get("ids", []))
    return {"post": msg["post_id"], "mention": v, "session": tgt["skey"]}


def _stay_silent(ctx, msg, query: str, route: dict) -> dict:
    """Помочь не могу — в тред молчу; вопрос прямо ко мне — строкой «к тебе»."""
    ctx.log.info(f"chat: упоминание {msg['post_id']} от {msg.get('author')} — молчу: {route.get('why', '')}"[:300])
    ctx.ledger.audit("chat.mention", msg["post_id"], "skip", str(route.get("why") or "")[:80], run_id=ctx.run_id)
    if _asks_owner(msg, query):
        # 02.12 (Елизаров про SteadyNow, motion-planning!322): вопрос прямо ко мне сочтён «чужой работой» — промолчал
        # и не сказал мне. Молчать в треде можно, терять вопрос — нет: строка «к тебе».
        inbox.to_human(
            ctx,
            "упоминание",
            act.thread_link(ctx, msg),
            f"вопрос от {msg.get('author', '?')} без ответа ({str(route.get('why') or '')[:120]}): {query[:160]}",
            once=f"mention:{msg['post_id']}",
        )
    inbox.mark(ctx, "chat", msg["post_id"], *msg.get("ids", []))
    return {"post": msg["post_id"], "mention": "skip"}


def _carry_out(ctx, msg, query: str, d: dict, tgt: dict, index: dict, can_work: bool) -> str:
    """Исполнитель разрешённого решения (answer / fix / read / task / fixes / human). → итоговый вердикт для журнала."""
    from orchestrator.agents.chat.actions import queue_task
    from orchestrator.agents.chat.mm_base import say, root_of

    v, root, mr, ticket = d["verdict"], root_of(msg), tgt["mr"], tgt["ticket"]
    if v == "answer":
        say(ctx, msg, act.with_label(d["reply"], tgt["label"]))
        sessions.remember_thread(ctx, root, session=tgt["key"])
    elif v in ("fix", "read"):
        act.queue_work(
            ctx,
            msg["post_id"],
            [{"n": 1, "task": d["task"], "to": status.mm(msg)}],
            skey=tgt["skey"],
            ticket=ticket,
            mr=mr if v == "fix" else None,
        )
        sessions.remember_thread(ctx, root, session=tgt["key"])
    elif v == "task":
        request = f"{act.thread_link(ctx, msg)} просит: {d['task']}"
        if queue_task(ctx, status.mm(msg), ticket, request):
            say(ctx, msg, f"взял в {ticket} — сделаю в задаче, MR пришлю сюда")
        sessions.remember_thread(ctx, root, session=tgt["key"])
    elif v == "ticket":
        v = _ticket(ctx, msg, query, d, can_work)
    elif v == "fixes":
        v = _fixes(ctx, msg, d, index, can_work)
    elif v == "human":
        inbox.to_human(
            ctx, "упоминание", act.thread_link(ctx, msg), (d["why"] or query)[:160], once=f"mention:{msg['post_id']}"
        )
    return v


def _ticket(ctx, msg, query: str, d: dict, can_work: bool) -> str:
    """Коллега просит завести задачу (рамка new_ticket) и, если do, сделать её — задача по свежему тикету на мне
    (рамка task_my_ticket; режим «только ответы» — только заводим). → итоговый вердикт для журнала."""
    from orchestrator.agents.chat.actions import make_ticket, queue_task

    to = status.mm(msg)
    take = d.get("do") and can_work and act.mode_of(ctx, "task", False) in ("auto", "notify")
    out = make_ticket(ctx, to, query, d["task"], " — взял в работу, MR пришлю сюда" if take else "")
    key = out.get("ticket", "")
    if not (key and take and out.get("assigned")):
        return "ticket"
    queue_task(ctx, to, key, f"{act.thread_link(ctx, msg)} просит: {d['task']}")
    ctx.report(
        "упоминание", f"по просьбе {msg.get('author', '?')} ({act.thread_link(ctx, msg)}) завёл {key} и взял в работу"
    )
    return "ticket+task"


def _fixes(ctx, msg, d: dict, index: dict, can_work: bool) -> str:
    """Ревью с явными правками по нескольким моим MR (act.queue_fixes); что не правка или MR не нашёлся — одной
    строкой ко мне. Автору — какие правки взял. → итоговый вердикт для журнала."""
    from orchestrator.agents.chat.mm_base import say

    taken, left = act.queue_fixes(
        ctx, d["fixes"], status.mm(msg), msg["post_id"], owner=False, can_work=can_work, index=index
    )
    left = ([d["human"]] if d.get("human") else []) + left
    if taken:
        took = "; ".join(f"{lbl} — {t[:90]}" for lbl, t, _ in taken)
        say(ctx, msg, f"взял правки: {took} — пришлю, как запушу")
        notify = [f"{lbl}: {t[:90]}" for lbl, t, nt in taken if nt]
        if notify:
            who = f"{msg.get('author', '?')} ({act.thread_link(ctx, msg)})"
            ctx.report("упоминание", f"по ревью {who} правлю: " + "; ".join(notify))
    if left:
        inbox.to_human(
            ctx, "упоминание", act.thread_link(ctx, msg), "; ".join(left)[:300], once=f"mention:{msg['post_id']}"
        )
    return "fixes" if taken else "human"
