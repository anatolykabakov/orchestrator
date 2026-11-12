"""gitlab_chat — команды `@qwen ...` в тредах GitLab MR. Тонкая обёртка над сессией opencode.

В МОём MR с тикетом беседа — ходы СЕССИИ ЗАДАЧИ (opencode.session.<тикет>, cwd=workspace, без
форка: разговор — часть задачи, его увидят следующие триаж/фикс), агент read-only (orc-reader) —
правки делают только ходы кодера. Иначе своя сессия по треду, как раньше. Резюмится между
сообщениями → человек может подключиться `opencode -s <id> --continue`.
opencode сам ходит read/grep/bash по чекауту MR и зовёт MCP (ci_health/mr_diff/gitlab_file/
grep/mrs_for_ticket/jira_search). Дедуп glc = mr#discussion#last_note_id; ответы агента помечены
AGENT_MARK и не двигают состояние треда. qwen_threads отдаёт только треды, которые начал ты.
"""

from __future__ import annotations

import os
import re
from contextlib import ExitStack

from ..core import ForEach, Limit, Produce, registry
from ..core.errors import SkipItem
from ..services import RepoBusy, ensure_repo, repo_lock
from . import prompts
from .taskctx import (
    READER,
    lockdir,
    open_task_session,
    parent_ticket,
    save_session,
    session_key,
    workspace,
)


def _key(item) -> str:
    return f"{item['mr']['id']}#{item['id']}#{item['last_note_id']}"


@registry.agent("gitlab_chat.poll")
def poll(ctx, _params):
    gl = ctx.services.gitlab
    if not hasattr(gl, "qwen_threads"):
        ctx.log.info("gitlab_chat: gitlab недоступен — пропуск")
        return []
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    found = gl.qwen_threads(trigger, limit=ctx.settings.get("gitlab_chat.poll_limit", 10))
    fresh = [m for m in found if not ctx.ledger.done("glc", _key(m))]
    ctx.log.info(f"gitlab_chat: {len(found)} с «{trigger}», {len(fresh)} новых")
    return fresh


@registry.agent("gitlab_chat.handle_one")
def handle_one(ctx, item):
    with ExitStack() as stack:  # repo_lock чекаута MR — до конца ответа
        return _handle(ctx, item, stack)


def _handle(ctx, item, stack):
    gl = ctx.services.gitlab
    mr = item["mr"]
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    query = item["text"].replace(trigger, "").strip()
    if not query:
        raise SkipItem(f"{mr['id']}#{item['id']}: пустой запрос")
    ticket = parent_ticket(mr)
    task_chat = bool(ticket and mr.get("mine"))  # мой MR задачи → сессия задачи
    if task_chat:
        skey = session_key(mr)
        resume, prefix = open_task_session(ctx, skey, ticket, mr, "glchat-ctx")
        wt, agent = workspace(ctx), READER
    else:
        skey = "opencode.session.glthread-" + re.sub(r"\W+", "-", f"{mr['id']}-{item['id']}")
        resume, prefix, agent = ctx.ledger.get_state(skey, "") or "", "", None
        # чекаут демона общий с fix-*/ревью (джобы параллельны): ensure_repo переключает ветку —
        # не посреди чужой сборки. Занят — не ждём (сборка до часа), ответим следующим тиком
        try:
            stack.enter_context(repo_lock(lockdir(ctx), mr["project"], wait=False))
        except RepoBusy as e:
            raise SkipItem(f"{mr['id']}#{item['id']}: {e} — отвечу следующим тиком") from e
        wt = ensure_repo(
            ctx.settings, gl, mr["project"], mr.get("branch", ""), ctx.log
        ) or os.path.expanduser("~")
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    transcript = item.get("transcript") or []
    prompt = prompts.render(
        "chat.mr",
        context=prefix,
        readonly=prompts.text("chat.readonly") + "\n" if task_chat else "",
        mr=mr["id"],
        url=mr.get("web_url", ""),
        ticket=f" — задача {ticket}" if ticket else "",
        history=prompts.block(prompts.render("chat.history", lines="\n\n".join(transcript[-8:])))
        if transcript
        else "",
        query=query,
    )
    try:
        final, sid = ctx.services.opencode.run(
            prompt,
            cwd=wt,
            resume=resume,
            agent=agent,
            stream_path=os.path.join(tracedir, f"oc-glchat-{ctx.run_id}.jsonl"),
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
    answer = (final or "").strip() or "(не удалось сформировать ответ)"
    if "<tool_call" in answer or "<|" in answer:  # утечка chat-шаблона qwen — это не ответ
        ctx.log.warn(f"{mr['id']}: шаблонный артефакт вместо ответа")
        answer = "(модель сбойнула формат ответа — переспроси, я на месте)"
    answer = answer[: ctx.settings.get("gitlab_chat.max_reply_chars", 8000)]
    if sid and task_chat:
        save_session(ctx, skey, sid, "glchat")
    elif sid:
        ctx.ledger.set_state(skey, sid)
    out = (
        answer + "\n\n" + getattr(gl, "AGENT_MARK", "")
    )  # подпись: qwen_threads отличит свои реплики
    if ctx.acting("gitlab_chat reply", f"{mr['id']}#{item['id']}"):
        gl.reply_thread(mr["id"], item["id"], out, role="chat")
    if not ctx.dry_run:
        ctx.ledger.mark("glc", _key(item))
    ctx.ledger.audit(
        "gitlab_chat.reply",
        f"{mr['id']}#{item['id']}",
        "ok" if not ctx.dry_run else "dry",
        query[:60],
        run_id=ctx.run_id,
    )
    return {"mr": mr["id"], "thread": item["id"], "chars": len(answer)}


@registry.agent("gitlab_chat.report")
def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"gitlab_chat готово: ответов={len(results)}")
    return {"handled": len(results), "details": results}


gitlab_chat = registry.pipeline(
    "gitlab_chat",
    [
        Produce(lambda ctx: None),
        poll,
        Limit(lambda ctx: ctx.settings.get("gitlab_chat.max_per_run", 2)),
        ForEach(handle_one, on_error="collect"),
        report,
    ],
)
