"""gitlab_chat — «@qwen …» в тредах моих MR (и мои @qwen в чужих): ход модели в сессии задачи или треда, ответ в тред.
Действия из ответа (правка в этом MR, задача по тикету, пауза, откат файла…) — тот же исполнитель, что у чата MM
(agents/chat/actions), ответ — по адресу треда (agents/shared/status). Джоба gitlab-chat раз в 5 мин.

Поток: chat_poll (треды, начатые мной, + продолжения фона) → thread_one: сессия → ход → текст → фон → действия.

Правила — в порядке проверки:
* команда — только моя: qwen_threads отдаёт треды, которые начал я; ответы помечены AGENT_MARK и состояние треда
  не двигают; дедуп glc = mr#discussion#last_note_id;
* пустой запрос — пропуск; на команде 👀, ход сорвался — копленное не публикуем, 👀 остаётся, тик повторит;
* мой MR с тикетом — сессия задачи (orc-reader, только чтение) под её локом и всегда форком: основную не засоряем;
  занята цепочкой задачи — форк без лока; иначе своя сессия треда (orc-chat, не полный bash) в чекауте MR;
* чекаут общий с fix-*/ревью: repo_lock без ожидания, занят — ответим следующим тиком;
* модель не ответила — повтор, после inbox.chat_attempts — честно в тред; артефакт шаблона qwen — не ответ;
* фон (стенд, A/B) ещё идёт — «слежу», вернусь сам; промежуточный шаг фона в тред не пишем;
* действия — общий исполнитель agents/chat/actions с рамками автономии; dry — ответ в аудит, наружу ничего.
"""

from __future__ import annotations

import collections
import os
import re
from contextlib import ExitStack
from dataclasses import dataclass

from orchestrator.core.errors import SkipItem
from orchestrator.core.services.vcs.repo import RepoBusy, ensure_repo, repo_lock
from orchestrator.agents.shared import capabilities as caps
from orchestrator.agents.shared import prompts
from orchestrator.agents.shared.session import READER, lockdir, open_task_session, parent_ticket, tracedir, workspace
from orchestrator.agents.chat import bg_watch
from orchestrator.agents.shared import inbox, status
from orchestrator.agents.chat.actions import actions, run_actions


def _chat_key(item) -> str:
    return f"{item['mr']['id']}#{item['id']}#{item['last_note_id']}"  # дедуп glc — прежний


def chat_poll(ctx, _params):
    gl = ctx.services.gitlab
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    found = gl.qwen_threads(trigger, limit=ctx.settings.get("gitlab_chat.poll_limit", 10))
    fresh = [m for m in found if not inbox.seen(ctx, "glc", _chat_key(m))]
    # фон, запущенный прошлыми ходами (стенд, A/B): упал — ответ в тред тут же; готов — продолжение хода
    cont = bg_watch.due(ctx, trigger, seen=lambda k: inbox.seen(ctx, "glc", k))
    if cont:
        ctx.log.info(f"gitlab_chat: фон готов — продолжаю в {len(cont)} тредах")
    ctx.log.info(f"gitlab_chat: {len(found)} с «{trigger}», {len(fresh)} новых")
    return cont + fresh  # продолжения первыми: их ждут дольше


def chat_one(ctx, item):
    try:
        with ExitStack() as stack:  # repo_lock чекаута MR и лок сессии задачи — до конца ответа
            return thread_one(ctx, item, stack)
    except BaseException:  # ход сорвался — повторит тик: копленное не публикуем, 👀 остаётся
        status.drop(status.gl(item["mr"]["id"], item["id"]))
        raise


@dataclass
class _Session:
    """Где и в какой сессии отвечаем: ключ ledger, сессия задачи или треда, резюм, контекст, чекаут, агент."""

    skey: str
    task_chat: bool
    resume: str = ""
    prefix: str = ""
    wt: str = ""
    agent: str = READER


def thread_one(ctx, item, stack) -> dict:
    mr = item["mr"]
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    query = item["text"].replace(trigger, "").strip()
    if not query:
        raise SkipItem(f"{mr['id']}#{item['id']}: пустой запрос")
    to = status.gl(mr["id"], item["id"], seen=_chat_key(item))
    status.begin(ctx, to, note=item.get("last_note_id"))  # 👀 на команде (agents/shared/status)
    ticket = parent_ticket(mr)
    s = _session(ctx, item, ticket, stack)

    final, sid = _turn(ctx, item, ticket, s, query)
    answer = _answer_text(ctx, item, final)
    text, acts, _broken = actions(answer[: ctx.settings.get("gitlab_chat.max_reply_chars", 8000)], caps.GL)
    if sid and not ctx.dry_run and not s.task_chat:  # форк сессии задачи не сохраняем — основная остаётся для работы
        ctx.ledger.set_state(s.skey, sid)

    watched = bg_watch.remember(ctx, item, query, text)  # стенд/A/B ещё идёт — демон вернётся в тред сам
    if watched and item.get("bg"):  # промежуточный шаг (фон → новый фон): в тред не пишем, ждём итога
        ctx.log.info(f"gitlab_chat: {mr['id']}#{item['id']} — продолжение запустило {', '.join(watched)}, жду итога")
        status.drop(to)  # ход без ответа: копленное не публикуем, 👀 остаётся до итога фона
        status.done(ctx, to)
        return {"mr": mr["id"], "thread": item["id"], "status": "silent", "silent": watched}
    if watched:
        text = re.sub(r"(?im)^.*(пингани|пинговни|напомни|переспроси)[^\n]*$", "", text).strip()
        text += f"\n\n_Слежу за {', '.join(watched)}: когда закончится — вернусь в этот тред сам._"
        status.pending(to)  # итог придёт позже — этот ответ станет «взял», 👀 остаётся

    tgt = {"mr": mr, "ticket": ticket, "skey": s.skey, "label": mr["id"].rsplit("/", 1)[-1]}
    out = run_actions(ctx, to, caps.GL, query, text, acts, tgt, thread="\n\n".join(item.get("transcript") or []))
    if ctx.dry_run:
        ctx.ledger.audit("gitlab_chat.reply", f"{mr['id']}#{item['id']}", "dry", query[:60], run_id=ctx.run_id)
    return {"mr": mr["id"], "thread": item["id"], "status": "watching" if watched else "replied", **out}


def _session(ctx, item, ticket, stack) -> _Session:
    """Сессия хода: мой MR задачи — сессия задачи под её локом (занята цепочкой — форк, не вклиниваемся);
    иначе своя сессия треда в чекауте MR под repo_lock (занят чужой сборкой — SkipItem, ответим следующим тиком)."""
    from orchestrator.core.slots import session_busy, session_chain

    mr = item["mr"]
    skey, task_chat = inbox.session_for(
        ticket, mr, "opencode.session.glthread-" + re.sub(r"\W+", "-", f"{mr['id']}-{item['id']}")
    )
    if task_chat and session_busy(skey, lockdir(ctx)):
        # в сессии задачи идёт цепочка (задача — часами): ход в форке — видит историю, не вклинивается
        return _Session(skey, True, resume=ctx.ledger.get_state(skey, "") or "", wt=workspace(ctx))
    if task_chat:  # мой MR задачи → сессия задачи, под её локом (не вклиниваться в чужую цепочку ходов)
        stack.enter_context(session_chain(skey, lockdir(ctx)))
        resume, prefix = open_task_session(ctx, skey, ticket, mr, "glchat-ctx")
        return _Session(skey, True, resume=resume, prefix=prefix, wt=workspace(ctx))
    # чекаут демона общий с fix-*/ревью (джобы параллельны): ensure_repo переключает ветку —
    # не посреди чужой сборки. Занят — не ждём (сборка до часа), ответим следующим тиком
    try:
        stack.enter_context(repo_lock(lockdir(ctx), mr["project"], wait=False))
    except RepoBusy as e:
        raise SkipItem(f"{mr['id']}#{item['id']}: {e} — отвечу следующим тиком") from e
    wt = ensure_repo(ctx.settings, ctx.services.gitlab, mr["project"], mr.get("branch", ""), ctx.log)
    return _Session(
        skey,
        False,
        resume=ctx.ledger.get_state(skey, "") or "",
        wt=wt or os.path.expanduser("~"),
        agent="orc-chat",  # не дефолтный агент с полным bash (S2)
    )


def _turn(ctx, item, ticket, s: _Session, query) -> tuple[str, str]:
    """Ход модели → (сырой ответ, сессия). Сбой движка — аудит и наверх: glc не помечен, тик повторит."""
    mr = item["mr"]
    transcript = item.get("transcript") or []
    prompt = prompts.render(
        "chat.mr",
        context=s.prefix,
        mr=mr["id"],
        url=mr.get("web_url", ""),
        ticket=f" — задача {ticket}" if ticket else "",
        history=prompts.block(prompts.render("chat.history", lines="\n\n".join(transcript[-8:]))) if transcript else "",
        query=query,
        actions=caps.hints(caps.GL),
    )
    try:
        return ctx.services.engine.run(
            prompt,
            cwd=s.wt,
            resume=s.resume,
            agent=s.agent,
            stream_path=os.path.join(tracedir(ctx), f"oc-glchat-{ctx.run_id}.jsonl"),
            # сессия задачи — всегда форк: ответ в треде видит историю работы, основную (для действий) не засоряет
            **({"fork": True} if (ctx.dry_run or s.task_chat) and s.resume else {}),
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


def _answer_text(ctx, item, final) -> str:
    """Текст ответа: пустой — повтор следующим тиком (после inbox.chat_attempts — честно об этом в тред);
    утечка chat-шаблона qwen — не ответ."""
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
        ctx.log.warn(f"{item['mr']['id']}: шаблонный артефакт вместо ответа")
        answer = "(модель сбойнула формат ответа — переспроси, я на месте)"
    return answer


def chat_report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(
        f"gitlab_chat готово: ответов={len(results)} | "
        + " ".join(f"{k}={v}" for k, v in collections.Counter(r.get("status", "?") for r in results).items())
    )
    return {"handled": len(results), "details": results}
