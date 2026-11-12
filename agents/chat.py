"""chat — ИИ-ассистент в Mattermost (@qwen в любом канале).

Тонкая обёртка над сессией opencode: беседа треда = одна сессия opencode (ключ в ledger),
резюмится между сообщениями → человек тоже может подключиться `opencode -s <id> --continue`.
opencode сам ходит read/grep/bash и зовёт MCP-тулзы (ci_health/mr_diff/gitlab_file/gitlab_grep/
mrs_for_ticket/jira_search). Dedup по post_id; ответ наружу под acting-гейтом.
"""

from __future__ import annotations

import os

from ..core import ForEach, Limit, Produce, registry
from ..core.errors import SkipItem
from . import prompts
from .taskctx import resolve_ticket


@registry.agent("chat.poll")
def poll(ctx, _params):
    mm = ctx.services.mattermost
    if mm is None or not hasattr(mm, "poll_mentions"):
        ctx.log.info("chat: mattermost недоступен — пропуск")
        return []
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    msgs = mm.poll_mentions(
        trigger,
        limit=ctx.settings.get("chat.poll_limit", 20),
        channel_max_age_s=int(ctx.settings.get("chat.channel_max_age_h", 24)) * 3600,
    )
    fresh = [m for m in msgs if not ctx.ledger.done("chat", m["post_id"])]
    ctx.log.info(f"chat: {len(msgs)} с «{trigger}», {len(fresh)} новых")
    return fresh


@registry.agent("chat.handle_one")
def handle_one(ctx, msg):
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    query = msg["text"].replace(trigger, "").strip()
    if not query:
        raise SkipItem(f"{msg['post_id']}: пустой запрос")
    root = os.path.expanduser(ctx.settings.get("chat.root", "~") or "~")
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    # беседа = сессия opencode по треду; резюмим между сообщениями (и для ручного подключения)
    skey = f"opencode.session.thread-{msg.get('root_id') or msg['post_id']}"
    resume = ctx.ledger.get_state(skey, "") or ""
    ticket = resolve_ticket(ctx, query)  # распознан тикет → подсказать контекст задачи
    prompt = prompts.render(
        "chat.mm",
        ticket=prompts.block(prompts.render("chat.ticket", ticket=ticket)) if ticket else "",
        query=query,
    )
    final, sid = ctx.services.opencode.run(
        prompt,
        cwd=root,
        resume=resume,
        stream_path=os.path.join(tracedir, f"oc-chat-{ctx.run_id}.jsonl"),
    )
    answer = (final or "").strip() or "(не удалось сформировать ответ)"
    if "<tool_call" in answer or "<|" in answer:  # утечка шаблона — это не ответ
        answer = "(модель сбойнула формат ответа — переспроси)"
    answer = answer[: ctx.settings.get("chat.max_reply_chars", 8000)]
    if sid:
        ctx.ledger.set_state(skey, sid)
    if ctx.acting("reply mattermost", msg["post_id"]):
        ctx.services.mattermost.reply(msg["channel_id"], answer, root_id=msg["root_id"])
    if not ctx.dry_run:  # помечаем только когда реально ответили
        ctx.ledger.mark("chat", msg["post_id"])
    ctx.ledger.audit(
        "chat.reply",
        msg["post_id"],
        "ok" if not ctx.dry_run else "dry",
        query[:60],
        run_id=ctx.run_id,
    )
    return {"post": msg["post_id"], "chars": len(answer)}


@registry.agent("chat.report")
def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"chat готово: ответов={len(results)}")
    return {"handled": len(results), "details": results}


chat = registry.pipeline(
    "chat",
    [
        Produce(lambda ctx: None),
        poll,
        Limit(lambda ctx: ctx.settings.get("chat.max_per_run", 5)),
        ForEach(handle_one, on_error="collect"),
        report,
    ],
)
