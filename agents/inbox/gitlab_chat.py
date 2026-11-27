"""gitlab_chat — команды «@qwen …» в тредах моих MR (и мои @qwen в чужих): свободный ход в сессии задачи/треда,
ответ в тред; просьба правки — fix в очереди work. Вынесено из inbox/gitlab.py (27.11, ревью)."""

from __future__ import annotations

import os
import re
from contextlib import ExitStack

from orchestrator.core import ForEach, Limit, Produce, registry
from orchestrator.core.errors import SkipItem
from orchestrator.services.vcs.repo import RepoBusy, ensure_repo, repo_lock
from orchestrator.agents import prompts
from orchestrator.agents.taskctx import READER, lockdir, open_task_session, parent_ticket, tracedir, workspace
from orchestrator.agents.inbox import bg_watch, core



# ---------------------------------------------------------------------------
# «@qwen …» в тредах моих MR — свободный ход (бывший agents/gitlab_chat.py)
# ---------------------------------------------------------------------------


def _chat_key(item) -> str:
    return f"{item['mr']['id']}#{item['id']}#{item['last_note_id']}"  # дедуп glc — прежний




@registry.agent("gitlab_chat.poll")
def chat_poll(ctx, _params):
    gl = ctx.services.gitlab
    if not hasattr(gl, "qwen_threads"):
        ctx.log.info("gitlab_chat: gitlab недоступен — пропуск")
        return []
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    found = gl.qwen_threads(trigger, limit=ctx.settings.get("gitlab_chat.poll_limit", 10))
    fresh = [m for m in found if not core.seen(ctx, "glc", _chat_key(m))]
    # фон, запущенный прошлыми ходами (стенд, A/B): упал — ответ в тред тут же; готов — продолжение хода
    cont = bg_watch.due(ctx, trigger, seen=lambda k: core.seen(ctx, "glc", k))
    if cont:
        ctx.log.info(f"gitlab_chat: фон готов — продолжаю в {len(cont)} тредах")
    ctx.log.info(f"gitlab_chat: {len(found)} с «{trigger}», {len(fresh)} новых")
    return cont + fresh  # продолжения первыми: их ждут дольше




@registry.agent("gitlab_chat.handle_one")
def chat_one(ctx, item):
    with ExitStack() as stack:  # repo_lock чекаута MR — до конца ответа
        return _chat(ctx, item, stack)




def _chat(ctx, item, stack):
    gl = ctx.services.gitlab
    mr = item["mr"]
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    query = item["text"].replace(trigger, "").strip()
    if not query:
        raise SkipItem(f"{mr['id']}#{item['id']}: пустой запрос")
    from orchestrator.agents.inbox import status

    status.begin_gl(ctx, mr["id"], item["id"], item.get("last_note_id"))  # 👀 на команде (inbox/status)
    ticket = parent_ticket(mr)
    skey, task_chat = core.session_for(
        ticket, mr, "opencode.session.glthread-" + re.sub(r"\W+", "-", f"{mr['id']}-{item['id']}")
    )
    from orchestrator.core.slots import session_busy, session_chain

    busy = task_chat and session_busy(skey, lockdir(ctx))
    if busy:  # в сессии задачи идёт цепочка (задача — часами): ход в форке — видит историю, не вклинивается
        resume, prefix, wt, agent = ctx.ledger.get_state(skey, "") or "", "", workspace(ctx), READER
    elif task_chat:  # мой MR задачи → сессия задачи, под её локом (не вклиниваться в чужую цепочку ходов)
        stack.enter_context(session_chain(skey, lockdir(ctx)))
        resume, prefix = open_task_session(ctx, skey, ticket, mr, "glchat-ctx")
        wt, agent = workspace(ctx), READER
    else:
        resume, prefix, agent = (
            ctx.ledger.get_state(skey, "") or "",
            "",
            "orc-chat",
        )  # не дефолтный агент с полным bash (S2)
        # чекаут демона общий с fix-*/ревью (джобы параллельны): ensure_repo переключает ветку —
        # не посреди чужой сборки. Занят — не ждём (сборка до часа), ответим следующим тиком
        try:
            stack.enter_context(repo_lock(lockdir(ctx), mr["project"], wait=False))
        except RepoBusy as e:
            raise SkipItem(f"{mr['id']}#{item['id']}: {e} — отвечу следующим тиком") from e
        wt = ensure_repo(ctx.settings, gl, mr["project"], mr.get("branch", ""), ctx.log) or os.path.expanduser("~")
    transcript = item.get("transcript") or []
    prompt = prompts.render(
        "chat.mr",
        context=prefix,
        readonly=prompts.text("chat.readonly") + "\n" if task_chat else "",
        mr=mr["id"],
        url=mr.get("web_url", ""),
        ticket=f" — задача {ticket}" if ticket else "",
        history=prompts.block(prompts.render("chat.history", lines="\n\n".join(transcript[-8:]))) if transcript else "",
        query=query,
    )
    try:
        final, sid = ctx.services.opencode.run(
            prompt,
            cwd=wt,
            resume=resume,
            agent=agent,
            stream_path=os.path.join(tracedir(ctx), f"oc-glchat-{ctx.run_id}.jsonl"),
            # сессия задачи — всегда форк: ответ в треде видит историю работы, основную (для действий) не засоряет
            **({"fork": True} if (ctx.dry_run or task_chat) and resume else {}),
        )
    except Exception as e:  # noqa: BLE001 — команда не потеряна: glc не помечен, тик повторит
        ctx.ledger.audit(
            "gitlab_chat.error",
            f"{mr['id']}#{item['id']}",
            "error",
            f"{type(e).__name__}: {e}"[:150],
            run_id=ctx.run_id,
        )
        raise
    answer = (final or "").strip()
    if not answer:  # модель не ответила: повтор следующим тиком, после 3 попыток — честно об этом в тред
        akey = f"glc.attempts.{_chat_key(item)}"
        n = int(ctx.ledger.get_state(akey, "0") or 0) + 1
        if not ctx.dry_run:
            ctx.ledger.set_state(akey, str(n))
        if n < int(ctx.settings.get("inbox.chat_attempts", 3)):
            raise RuntimeError(f"модель не ответила (попытка {n}) — повторю")
        answer = f"не получилось ответить: модель не ответила {n} раза подряд — переспроси позже"
    if "<tool_call" in answer or "<|" in answer:  # утечка chat-шаблона qwen — это не ответ
        ctx.log.warn(f"{mr['id']}: шаблонный артефакт вместо ответа")
        answer = "(модель сбойнула формат ответа — переспроси, я на месте)"
    answer = answer[: ctx.settings.get("gitlab_chat.max_reply_chars", 8000)]
    answer = _chat_actions(ctx, mr, item, skey, ticket, answer)  # «fix» — правка в этом MR через очередь work
    watched = bg_watch.remember(ctx, item, query, answer)  # стенд/A/B ещё идёт — демон вернётся в тред сам
    if watched and item.get("bg"):  # промежуточный шаг (фон → новый фон): в тред не пишем, ждём итога
        if sid and not ctx.dry_run and not task_chat:
            ctx.ledger.set_state(skey, sid)
        ctx.log.info(f"gitlab_chat: {mr['id']}#{item['id']} — продолжение запустило {', '.join(watched)}, жду итога")
        core.mark(ctx, "glc", _chat_key(item))
        return {"mr": mr["id"], "thread": item["id"], "silent": watched}
    if watched:
        answer = re.sub(r"(?im)^.*(пингани|пинговни|напомни|переспроси)[^\n]*$", "", answer).strip()
        answer += f"\n\n_Слежу за {', '.join(watched)}: когда закончится — вернусь в этот тред сам._"
        status.watch_gl(mr["id"], item["id"])  # итог придёт позже — этот ответ станет «взял», 👀 остаётся
    if task_chat:
        pass  # форк — основную сессию задачи не трогаем (контекст, восстановленный open_task_session, в ней уже)
    elif sid and not ctx.dry_run:
        ctx.ledger.set_state(skey, sid)
    where = f"{mr['id']}#{item['id']}"
    # одна нота с AGENT_MARK (qwen_threads отличит свои реплики); правка в MR — «взял», итог потом правит её; 👀 → ✅
    status.finish_gl(ctx, mr["id"], item["id"], answer)
    if ctx.dry_run:
        ctx.ledger.audit("gitlab_chat.reply", where, "dry", query[:60], run_id=ctx.run_id)
    core.mark(ctx, "glc", _chat_key(item))
    return {"mr": mr["id"], "thread": item["id"], "chars": len(answer)}




def _chat_actions(ctx, mr, item, skey, ticket, answer: str) -> str:
    """Блок действий в ответе (inbox/mm.actions) через реестр возможностей (agents/capabilities, вход gl): сейчас это
    fix — правка в этом моём MR (очередь work — сборка, push), итог ответом в этот тред GitLab. Действия без
    исполнителя для треда MR не выполняем — остаётся текст. Несколько одинаковых — одним заданием."""
    from orchestrator.agents import capabilities as caps
    from orchestrator.agents.inbox.mm import actions

    text, acts, _ = actions(answer)
    lead = text + "\n\n" if text else ""
    args: dict[str, list[str]] = {}
    for a in acts:
        ((k, v),) = a.items()
        if k in caps.names("gl"):
            args.setdefault(k, []).append(v)
    if not args:
        return text or answer
    notes = []
    for k, vs in args.items():
        call = caps.Call(arg="; ".join(vs), owner=True, mr=mr, item=item, skey=skey, ticket=ticket)
        mode, why = caps.can(ctx, k, call, "gl")
        notes.append(caps.run(ctx, k, call, "gl").get("note", "") if mode in ("auto", "notify") else why)
    return lead + "\n".join(n for n in notes if n)




def fix_in_thread(ctx, c) -> dict:
    """Возможность fix из треда MR: задание work, итог — ответом в этот тред."""
    from orchestrator.agents.inbox import act

    act.queue_work(
        ctx,
        f"gl:{_chat_key(c.item)}",
        [{"n": 1, "task": c.arg, "to": act.to_gl(c.mr["id"], c.item["id"])}],
        skey=c.skey,
        ticket=c.ticket,
        mr=c.mr,
    )
    return {"note": "взял правку — коммит пришлю ответом в этот тред"}




def check_fix(ctx, c) -> str:
    """Правка — только в моём MR (fail-closed: mine должен быть True)."""
    if c.mr is not None and c.mr.get("mine") is not True:
        return "правку в чужом MR не беру — это решает автор"
    return ""




@registry.agent("gitlab_chat.report")
def chat_report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"gitlab_chat готово: ответов={len(results)}")
    return {"handled": len(results), "details": results}




gitlab_chat = registry.pipeline(
    "gitlab_chat",
    [
        Produce(lambda ctx: None),
        chat_poll,
        Limit(lambda ctx: ctx.settings.get("gitlab_chat.max_per_run", 2)),
        ForEach(chat_one, on_error="collect"),
        chat_report,
    ],
)
