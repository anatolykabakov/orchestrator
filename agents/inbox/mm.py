"""inbox/mm — адаптер Mattermost (пайплайн chat): ИИ-ассистент по моим @qwen в любом канале.

Тонкая обёртка над сессией opencode: беседа треда = одна сессия opencode (ключ в ledger),
резюмится между сообщениями → человек тоже может подключиться `opencode -s <id> --continue`.
opencode сам ходит read/grep/bash и зовёт MCP-тулзы (ci_health/mr_diff/gitlab_file/gitlab_grep/
mrs_for_ticket/jira_search). Dedup по post_id; ответ наружу под acting-гейтом.
Вопрос — ответ сразу (джоба chat с приоритетом на слот модели). Сообщение «похоже на работу» (слова из
inbox.mm_work_words: «проанализируй», «в фоне»…) — оркестратор сам (без модели) отвечает «взял», а ТОТ ЖЕ
свободный ход (промпт chat.mm, сессия треда) уходит в очередь work (inbox/queue); итог — в тред.
"""

from __future__ import annotations

import os

from ...core import ForEach, Limit, Produce, registry
from ...core.errors import SkipItem
from .. import prompts
from ..taskctx import resolve_ticket
from . import core, queue

WORK_KIND = "mm.chat"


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
    fresh = [m for m in msgs if not core.seen(ctx, "chat", m["post_id"])]
    ctx.log.info(f"chat: {len(msgs)} с «{trigger}», {len(fresh)} новых")
    return fresh


def _query(ctx, msg) -> str:
    return msg["text"].replace(ctx.settings.get("chat.trigger", "@qwen"), "").strip()


def thread_key(msg) -> str:
    """Сессия треда MM (ключ в ledger прежний)."""
    return f"opencode.session.thread-{msg.get('root_id') or msg['post_id']}"


def _has_words(ctx, query: str, setting: str, default=()) -> bool:
    low = query.lower()
    words = ctx.settings.get(setting)
    return any(str(w).lower() in low for w in (default if words is None else words) or [] if w)


def looks_like_work(ctx, query: str) -> bool:
    """Длинная работа (анализ бегов, «в фоне») — простая эвристика по словам из inbox.mm_work_words."""
    return _has_words(ctx, query, "inbox.mm_work_words")


def _short(text: str, n: int = 120) -> str:
    one = " ".join((text or "").split())
    return one[:n] + ("…" if len(one) > n else "")


def answer(ctx, msg, query: str) -> int:
    """Свободный ход в сессии треда (промпт chat.mm) → ответ тредом. → длина ответа."""
    root = os.path.expanduser(ctx.settings.get("chat.root", "~") or "~")
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    # беседа = сессия opencode по треду; резюмим между сообщениями (и для ручного подключения)
    skey, _ = core.session_for(core.Request("mm", text=query, reply_to=msg.get("root_id", "")), thread_key(msg))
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
    text = (final or "").strip() or "(не удалось сформировать ответ)"
    if "<tool_call" in text or "<|" in text:  # утечка шаблона — это не ответ
        text = "(модель сбойнула формат ответа — переспроси)"
    text = text[: ctx.settings.get("chat.max_reply_chars", 8000)]
    if sid:
        ctx.ledger.set_state(skey, sid)
    if ctx.acting("reply mattermost", msg["post_id"]):
        ctx.services.mattermost.reply(msg["channel_id"], text, root_id=msg["root_id"])
    return len(text)


def _take_work(ctx, msg, query: str) -> dict:
    """«Похоже на работу»: в очередь work + «взял» в тред (без модели)."""
    wid = queue.enqueue(ctx, WORK_KIND, msg["post_id"], msg)
    if wid and ctx.acting("reply mattermost", msg["post_id"]):
        ctx.services.mattermost.reply(
            msg["channel_id"], f"взял: {_short(query)} — делаю в фоне, итог напишу сюда", root_id=msg["root_id"])
    core.mark(ctx, "chat", msg["post_id"])  # в очереди — сообщение обработано: poll его больше не берёт
    ctx.ledger.audit("chat.queued", msg["post_id"], "ok" if not ctx.dry_run else "dry", query[:60],
                     run_id=ctx.run_id)
    return {"post": msg["post_id"], "queued": wid}


@registry.agent("chat.handle_one")
def handle_one(ctx, msg):
    query = _query(ctx, msg)
    if not query:
        raise SkipItem(f"{msg['post_id']}: пустой запрос")
    if looks_like_work(ctx, query):
        return _take_work(ctx, msg, query)
    chars = answer(ctx, msg, query)
    core.mark(ctx, "chat", msg["post_id"])  # помечаем только когда реально ответили (dry — нет)
    ctx.ledger.audit(
        "chat.reply",
        msg["post_id"],
        "ok" if not ctx.dry_run else "dry",
        query[:60],
        run_id=ctx.run_id,
    )
    return {"post": msg["post_id"], "chars": chars}


@queue.handler(WORK_KIND)
def run_queued(ctx, msg) -> dict:
    """Ход из очереди work: тот же свободный ход chat.mm в той же сессии треда, итог — в тред."""
    query = _query(ctx, msg)
    chars = answer(ctx, msg, query)
    ctx.ledger.audit("chat.reply", msg["post_id"], "ok" if not ctx.dry_run else "dry", query[:60],
                     run_id=ctx.run_id)
    return {"post": msg["post_id"], "chars": chars}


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
