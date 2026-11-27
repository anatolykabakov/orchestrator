"""Чат MM — общее: опрос-фильтры, ключи тредов, ход модели в сессии работы, отправка в тред. Разрез mm.py по задачам — 27.11, ревью."""

from __future__ import annotations

import os
import re


CHAT_AGENT = "orc-chat"  # deploy/opencode-agents.json: чтение + MCP, bash по белому списку


WORK_KIND = "mm.chat"




# 26.11 (ревью сессий): корни тредов notify (📣/📋/🧵/📈/🧐 …) без подписи ИИ — чат принял корень дневного треда
# с подсказкой «@qwen …» за команду владельца и выдал pin с owner=True
_DAEMON_POST = re.compile(r"^\s*(\*\*[\w .-]+\*\*|СТАТУС ·|📣|📋|🧵|📈|🧐|🩺|📊|🗓|📝)")  # 📝 — черновик мне в ЛС




def _from_daemon(text: str) -> bool:
    from orchestrator.services.disclosure import is_ai

    return bool(_DAEMON_POST.match(text)) or is_ai(text)




def _query(ctx, msg) -> str:
    return msg["text"].replace(ctx.settings.get("chat.trigger", "@qwen"), "").strip()




def root_of(msg) -> str:
    """Корень беседы: тред (root_id / сам пост) или личка целиком («dm-<канал>»: там треды не в ходу)."""
    return msg.get("thread") or msg.get("root_id") or msg["post_id"]




def thread_key(msg) -> str:
    """Сессия треда MM (ключ в ledger прежний); у лички — одна на канал."""
    return f"opencode.session.thread-{root_of(msg)}"




def _short(text: str, n: int = 120) -> str:
    one = " ".join((text or "").split())
    return one[:n] + ("…" if len(one) > n else "")




def _turn(ctx, msg, prompt: str, tgt: dict | None = None) -> str:
    """Свободный ход → текст ответа (как есть, без отправки). С целью (MR / задача из inbox/sessions) — ход в
    ФОРКЕ её сессии: видит историю работы, а основная сессия остаётся для действий (чат её не засоряет). Форк —
    свой у треда: следующие сообщения треда продолжают его (беседа не теряется). Без цели — сессия треда."""
    from orchestrator.agents.inbox import sessions
    from orchestrator.agents.taskctx import workspace

    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    root = root_of(msg)
    skey = (tgt or {}).get("skey") or thread_key(msg)
    from orchestrator.agents.taskctx import _remember_size, _size

    from orchestrator.agents.taskctx import ROTATE_TOKENS

    limit = int(ctx.settings.get("session.rotate_tokens", ROTATE_TOKENS) or 0)

    def big(sid: str) -> bool:  # 26.11 (ревью сессий): ходы чата начинались с 206–255 тыс. токенов — у предела окна
        sz = _size(ctx, sid) if sid else {}
        return bool(limit and (sz.get("ctx", 0) >= limit or sz.get("compacted")))

    if skey != thread_key(msg):
        fork = sessions.thread_fork(ctx, root)
        own = fork.get("of") == skey and fork.get("sid")  # форк этого треда от этой сессии уже есть — продолжаем
        if own and big(own):
            ctx.log.info(f"chat: форк треда {root[:8]} разросся — новый форк от сессии {skey}")
            own = ""
        resume = own or (ctx.ledger.get_state(skey, "") or "")
        fork_flag, cwd = bool(resume) and (not own or ctx.dry_run), workspace(ctx)
    else:
        resume = ctx.ledger.get_state(skey, "") or ""
        if big(resume):
            ctx.log.info(f"chat: сессия треда {root[:8]} разрослась — начинаю новую")
            resume = ""
        fork_flag = bool(resume) and ctx.dry_run  # dry — форк: живая сессия не меняется
        cwd = os.path.expanduser(ctx.settings.get("chat.root", "~") or "~")
    # orc-chat: bash по белому списку, без правок и push — не дефолтный агент с полным bash (ревью кода, S2)
    final, sid = ctx.services.opencode.run(
        prompt,
        cwd=cwd,
        agent=CHAT_AGENT,
        resume=resume,
        stream_path=os.path.join(tracedir, f"oc-chat-{ctx.run_id}.jsonl"),
        **({"fork": True} if fork_flag else {}),
    )
    if sid and not ctx.dry_run:
        _remember_size(ctx, sid, ctx.services.opencode)  # размер контекста — для ротации следующим сообщением
        from ..taskctx import label_session

        if skey != thread_key(msg):
            sessions.thread_fork(ctx, root, of=skey, sid=sid)  # основную сессию задачи не трогаем
        else:
            ctx.ledger.set_state(skey, sid)
        label_session(ctx, skey, sid, ctx.services.opencode)  # [ADAS-N] / [чат] в заголовке (страница сессий)
    text = (final or "").strip()
    if not text and sid and not ctx.dry_run:
        # 22.11 (ревью сессий ADAS-55322): ход прервался («Tool execution interrupted») — повтор слал тот же промпт,
        # и вся работа хода (197 тыс. токенов) делалась заново; собранное уже в сессии — короткий ход «ответь сейчас»
        final, _ = ctx.services.opencode.run(
            "Ход прервался. Дай ответ на сообщение выше по уже собранному — без новых поисков и вызовов.",
            cwd=cwd,
            agent=CHAT_AGENT,
            resume=sid,
            timeout=600,
            stream_path=os.path.join(tracedir, f"oc-chat-finish-{ctx.run_id}.jsonl"),
        )
        text = (final or "").strip()
    if not text:  # модель не ответила (таймаут/сбой) — не заглушка в тред, а повтор (_give_up_after / очередь)
        raise RuntimeError("модель не ответила")
    if "<tool_call" in text or "<|" in text:  # утечка шаблона — это не ответ
        text = "(модель сбойнула формат ответа — переспроси)"
    return text




def _send(ctx, msg, text: str) -> None:
    """Ответ в тред Mattermost — через шлюз эффекта (dry → лог, live → отправка → audit mm.reply). Во время хода
    по запросу (inbox/status) строка не публикуется, а уходит в общий ответ хода — одно сообщение на запрос."""
    from orchestrator.agents.inbox import status

    if status.note(ctx, msg, text):
        return
    ctx.effect(
        "reply mattermost",
        msg["post_id"],
        lambda: ctx.services.mattermost.reply(msg["channel_id"], text, root_id=msg.get("root_id") or None),
        audit="mm.reply",
        detail=text[:80],
    )




def _reply(ctx, msg, text: str) -> int:
    """Итог по запросу — одно сообщение (inbox/status.finish: заглушка снята, копленные строки хода — в нём же)."""
    from orchestrator.agents.inbox import status

    return status.finish(ctx, msg, text)
