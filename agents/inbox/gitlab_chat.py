"""gitlab_chat — «@qwen …» в тредах моих MR (и мои @qwen в чужих): ход модели в сессии задачи или треда, ответ в тред.
Действия из ответа (правка в этом MR, задача по тикету, пауза, откат файла…) — тот же исполнитель, что у чата MM
(inbox/actions), ответ — по адресу треда (inbox/status).

Джоба gitlab-chat раз в 5 мин. В МОём MR с тикетом — ход сессии задачи (orc-reader, без форка: разговор — часть
задачи); иначе своя сессия треда (glthread-…) в чекауте MR. Дедуп glc = mr#discussion#last_note_id; ответы помечены
AGENT_MARK и не двигают состояние треда; qwen_threads отдаёт только треды, которые начал ты."""

from __future__ import annotations

import os
import re
from contextlib import ExitStack

from orchestrator.core import ForEach, Limit, Produce, registry
from orchestrator.core.errors import SkipItem
from orchestrator.services.vcs.repo import RepoBusy, ensure_repo, repo_lock
from orchestrator.agents import capabilities as caps
from orchestrator.agents import prompts
from orchestrator.agents.taskctx import READER, lockdir, open_task_session, parent_ticket, tracedir, workspace
from orchestrator.agents.inbox import bg_watch, core, status
from orchestrator.agents.inbox.actions import actions, run_actions


def _chat_key(item) -> str:
    return f"{item['mr']['id']}#{item['id']}#{item['last_note_id']}"  # дедуп glc — прежний


def chat_poll(ctx, _params):
    gl = ctx.services.gitlab
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    found = gl.qwen_threads(trigger, limit=ctx.settings.get("gitlab_chat.poll_limit", 10))
    fresh = [m for m in found if not core.seen(ctx, "glc", _chat_key(m))]
    # фон, запущенный прошлыми ходами (стенд, A/B): упал — ответ в тред тут же; готов — продолжение хода
    cont = bg_watch.due(ctx, trigger, seen=lambda k: core.seen(ctx, "glc", k))
    if cont:
        ctx.log.info(f"gitlab_chat: фон готов — продолжаю в {len(cont)} тредах")
    ctx.log.info(f"gitlab_chat: {len(found)} с «{trigger}», {len(fresh)} новых")
    return cont + fresh  # продолжения первыми: их ждут дольше


def chat_one(ctx, item):
    try:
        with ExitStack() as stack:  # repo_lock чекаута MR — до конца ответа
            return _chat(ctx, item, stack)
    except BaseException:  # ход сорвался — повторит тик: копленное не публикуем, 👀 остаётся
        status.drop(status.gl(item["mr"]["id"], item["id"]))
        raise


def _chat(ctx, item, stack):
    gl = ctx.services.gitlab
    mr = item["mr"]
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    query = item["text"].replace(trigger, "").strip()
    if not query:
        raise SkipItem(f"{mr['id']}#{item['id']}: пустой запрос")
    to = status.gl(mr["id"], item["id"], seen=_chat_key(item))
    status.begin(ctx, to, note=item.get("last_note_id"))  # 👀 на команде (inbox/status)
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
        mr=mr["id"],
        url=mr.get("web_url", ""),
        ticket=f" — задача {ticket}" if ticket else "",
        history=prompts.block(prompts.render("chat.history", lines="\n\n".join(transcript[-8:]))) if transcript else "",
        query=query,
        actions=caps.hints(caps.GL),
    )
    try:
        final, sid = ctx.services.engine.run(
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
    text, acts, _broken = actions(answer[: ctx.settings.get("gitlab_chat.max_reply_chars", 8000)], caps.GL)
    if sid and not ctx.dry_run and not task_chat:  # форк сессии задачи не сохраняем — основная остаётся для работы
        ctx.ledger.set_state(skey, sid)
    watched = bg_watch.remember(ctx, item, query, text)  # стенд/A/B ещё идёт — демон вернётся в тред сам
    if watched and item.get("bg"):  # промежуточный шаг (фон → новый фон): в тред не пишем, ждём итога
        ctx.log.info(f"gitlab_chat: {mr['id']}#{item['id']} — продолжение запустило {', '.join(watched)}, жду итога")
        status.drop(to)  # ход без ответа: копленное не публикуем, 👀 остаётся до итога фона
        status.done(ctx, to)
        return {"mr": mr["id"], "thread": item["id"], "silent": watched}
    if watched:
        text = re.sub(r"(?im)^.*(пингани|пинговни|напомни|переспроси)[^\n]*$", "", text).strip()
        text += f"\n\n_Слежу за {', '.join(watched)}: когда закончится — вернусь в этот тред сам._"
        status.pending(to)  # итог придёт позже — этот ответ станет «взял», 👀 остаётся
    tgt = {"mr": mr, "ticket": ticket, "skey": skey, "label": mr["id"].rsplit("/", 1)[-1]}
    out = run_actions(ctx, to, caps.GL, query, text, acts, tgt, thread="\n\n".join(transcript))
    if ctx.dry_run:
        ctx.ledger.audit("gitlab_chat.reply", f"{mr['id']}#{item['id']}", "dry", query[:60], run_id=ctx.run_id)
    return {"mr": mr["id"], "thread": item["id"], **out}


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
