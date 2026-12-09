"""Чат MM — общее: опрос-фильтры, ключи тредов, ход модели в сессии работы, отправка в тред. Разрез mm.py по задачам — 27.11, ревью."""

from __future__ import annotations

import os
import re

CHAT_AGENT = "orc-chat"  # deploy/opencode-agents.json: чтение + MCP, bash по белому списку


WORK_KIND = "mm.chat"


# 26.11 (ревью сессий): корни тредов notify (📣/📋/🧵/📈/🧐 …) без подписи ИИ — чат принял корень дневного треда
# с подсказкой «@qwen …» за команду владельца и выдал pin с owner=True
_DAEMON_POST = re.compile(r"^\s*(\*\*[\w .-]+\*\*|СТАТУС ·|📣|📋|🧵|📈|🧐|🩺|📊|🗓|📝)")  # 📝 — черновик мне в ЛС


def from_daemon(text: str) -> bool:
    from orchestrator.core.services.disclosure import is_ai

    return bool(_DAEMON_POST.match(text)) or is_ai(text)


def query_of(ctx, msg) -> str:
    return msg["text"].replace(ctx.settings.get("chat.trigger", "@qwen"), "").strip()


def root_of(msg) -> str:
    """Корень беседы: тред (root_id / сам пост) или личка целиком («dm-<канал>»: там треды не в ходу)."""
    return msg.get("thread") or msg.get("root_id") or msg["post_id"]


def thread_key(msg) -> str:
    """Сессия треда MM (ключ в ledger прежний); у лички — одна на канал."""
    return f"opencode.session.thread-{root_of(msg)}"


def short(text: str, n: int = 120) -> str:
    one = " ".join((text or "").split())
    return one[:n] + ("…" if len(one) > n else "")


def chat_turn(ctx, msg, prompt: str, tgt: dict | None = None) -> str:
    """Свободный ход → текст ответа (как есть, без отправки). С целью (MR / задача из agents/chat/sessions) — ход в
    ФОРКЕ её сессии: видит историю работы, а основная сессия остаётся для действий (чат её не засоряет). Форк —
    свой у треда: следующие сообщения треда продолжают его (беседа не теряется). Без цели — сессия треда."""
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    skey = (tgt or {}).get("skey") or thread_key(msg)
    resume, fork, cwd = _session(ctx, msg, skey)
    # orc-chat: bash по белому списку, без правок и push — не дефолтный агент с полным bash (ревью кода, S2)
    final, sid = ctx.services.engine.run(
        prompt,
        cwd=cwd,
        agent=CHAT_AGENT,
        resume=resume,
        stream_path=os.path.join(tracedir, f"oc-chat-{ctx.run_id}.jsonl"),
        **({"fork": True} if fork else {}),
    )
    if sid and not ctx.dry_run:
        _remember(ctx, msg, skey, sid)
    text = (final or "").strip()
    if not text and sid and not ctx.dry_run:
        text = _finish_interrupted(ctx, sid, cwd, tracedir)
    if not text:  # модель не ответила (таймаут/сбой) — не заглушка в тред, а повтор (_give_up_after / очередь)
        raise RuntimeError("модель не ответила")
    if "<tool_call" in text or "<|" in text:  # утечка шаблона — это не ответ
        text = "(модель сбойнула формат ответа — переспроси)"
    return text


def _session(ctx, msg, skey: str) -> tuple[str, bool, str]:
    """Где ходить → (резюм, форк ли, cwd). Сессия работы — форк треда от неё (свой, продолжается); разросся — новый.
    Сессия треда — разрослась → новая; dry — форк: живая сессия не меняется."""
    from orchestrator.agents.chat import sessions
    from orchestrator.agents.shared.session import ROTATE_TOKENS, _size, workspace

    root = root_of(msg)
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
        return resume, bool(resume) and (not own or ctx.dry_run), workspace(ctx)
    resume = ctx.ledger.get_state(skey, "") or ""
    if big(resume):
        ctx.log.info(f"chat: сессия треда {root[:8]} разрослась — начинаю новую")
        resume = ""
    return resume, bool(resume) and ctx.dry_run, os.path.expanduser(ctx.settings.get("chat.root", "~") or "~")


def _remember(ctx, msg, skey: str, sid: str) -> None:
    """Сессия после хода: размер (ротация следующим сообщением), форк треда или сессия треда, метка в заголовке.
    Основную сессию задачи не трогаем."""
    from orchestrator.agents.chat import sessions
    from orchestrator.agents.shared.session import _remember_size, label_session

    _remember_size(ctx, sid, ctx.services.engine)
    if skey != thread_key(msg):
        sessions.thread_fork(ctx, root_of(msg), of=skey, sid=sid)
    else:
        ctx.ledger.set_state(skey, sid)
    label_session(ctx, skey, sid, ctx.services.engine)  # [ADAS-N] / [чат] в заголовке (страница сессий)


def _finish_interrupted(ctx, sid: str, cwd: str, tracedir: str) -> str:
    """22.11 (ревью сессий ADAS-55322): ход прервался («Tool execution interrupted») — повтор слал тот же промпт,
    и вся работа хода (197 тыс. токенов) делалась заново; собранное уже в сессии — короткий ход «ответь сейчас»."""
    final, _ = ctx.services.engine.run(
        "Ход прервался. Дай ответ на сообщение выше по уже собранному — без новых поисков и вызовов.",
        cwd=cwd,
        agent=CHAT_AGENT,
        resume=sid,
        timeout=600,
        stream_path=os.path.join(tracedir, f"oc-chat-finish-{ctx.run_id}.jsonl"),
    )
    return (final or "").strip()


def say(ctx, msg, text: str) -> None:
    """Строка в тред Mattermost (во время хода — в общий ответ, agents/shared/status)."""
    from orchestrator.agents.shared import status

    status.say(ctx, status.mm(msg), text)
