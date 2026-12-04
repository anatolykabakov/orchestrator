"""inbox/mm — адаптер Mattermost (пайплайн chat): ИИ-ассистент по моим @qwen в любом канале; упоминания меня
другими людьми — inbox/mention (отвечает, только если явно поможет, в нужной сессии).

Тонкая обёртка над сессией opencode: беседа треда = одна сессия opencode (ключ в ledger),
резюмится между сообщениями → человек тоже может подключиться `opencode -s <id> --continue`.
opencode сам ходит read/grep/bash и зовёт MCP-тулзы (ci_health/mr_diff/gitlab_file/gitlab_grep/
mrs_for_ticket/jira_search). Dedup по post_id; ответ наружу под acting-гейтом.
Вопрос — ответ сразу (джоба chat с приоритетом на слот модели). Остальное решает модель по смыслу, слов-триггеров
нет: в ходе chat.mm она в конце ответа даёт блок ```json {"actions": [...]}``` (actions()), оркестратор выполняет по
порядку (несколько — составные просьбы, «заведи и сделай» → ticket, do new): background — «взял», задача в очередь
work (inbox/queue), там ход chat.mm_background в той же сессии треда, итог — в тред; ticket — ход
inbox.ticket_from_thread (пересказ треда и ссылок) → тикет на меня; do <ключ> — тикет мой → в очередь work пайплайн
task по тикету (анализ, правки, MR по репам) → «взял», по итогу ссылки на MR в тред.
ticket от модели — один короткий ход пересказа в сессии треда
(inbox.ticket_from_thread → {summary, description}) → тикет в Jira (inbox.ticket_project / ticket_type) на
меня → сессия треда становится сессией задачи (opencode.session.<тикет>: дальше комментарии тикета ведёт
inbox/jira в ней же) → в тред ссылка. dry: тикет не заводится, черновик — в лог и traces.
"""

from __future__ import annotations

from orchestrator.core import ForEach, Limit, Produce, registry
from orchestrator.core.errors import SkipItem
from orchestrator.services import identity  # noqa: F401 — тесты патчат mm.identity
from orchestrator.agents import prompts
from orchestrator.agents.taskctx import resolve_ticket

from orchestrator.agents.inbox import core, queue
from orchestrator.agents.inbox.act import TASK_KIND  # noqa: F401 — одно имя вида задания на inbox
from orchestrator.agents.inbox.mm_base import CHAT_AGENT  # noqa: F401
from orchestrator.agents.inbox.mm_base import (  # noqa: F401 — реэкспорт (тесты, mention, follow)
    WORK_KIND,
    _DAEMON_POST,
    _from_daemon,
    _query,
    _reply,
    _send,
    _short,
    _turn,
    root_of,
    thread_key,
)
from orchestrator.agents.inbox.mm_context import (  # noqa: F401 — реэкспорт (тесты, mention, follow)
    HISTORY_Q,
    _card,
    _channel_block,
    _posts_text,
    _ride_branch,
    _ride_facts,
    _target,
    _thread_block,
)
from orchestrator.agents.inbox.mm_actions import (  # noqa: F401 — реэкспорт (тесты, mention, follow)
    MAX_ACTIONS,
    UNBACKED_NOTE,
    WHEN_READY,
    _ACT_BLOCK,
    _ASK_TICKET,
    _CLAIM,
    _KEY,
    _WRITE,
    _aw,
    _do,
    _fix_mr,
    _gitlab,
    _make_ticket,
    _mr_link,
    _register,
    _ride_mr,
    _run_actions,
    _take_fix,
    _take_hold,
    _take_pin,
    _take_ride_merge,
    _take_ride_update,
    _take_task,
    _take_wait,
    _take_work,
    _ticket_asked,
    actions,
    queue_task,
    unbacked_claim,
)
from orchestrator.agents.inbox.mm_work import (  # noqa: F401 — реэкспорт (тесты, mention, follow)
    DESCRIBE_KIND,
    DIGEST_KIND,
    _done,
    _plural,
    _request_with_thread,
    _task_summary,
    run_describe,
    run_digest,
    run_task,
)


@registry.agent("chat.poll")
def poll(ctx, _params):
    mm = ctx.services.mattermost
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    msgs = mm.poll_mentions(
        trigger,
        limit=ctx.settings.get("chat.poll_limit", 20),
        channel_max_age_s=int(ctx.settings.get("chat.channel_max_age_h", 24)) * 3600,
    )
    if mm.search_error:
        ctx.log.warn(f"chat: поиск @qwen по каналам не прошёл ({mm.search_error}) — видны только ЛС")
    # посты самого демона (уведомления «**джоба**», дайджест, ответы с подписью ИИ) идут под моим аккаунтом и
    # бывают с «@qwen» в подсказке команды — это не мои запросы: без фильтра чат отвечал бы сам себе
    msgs = [m for m in msgs if not _from_daemon(m.get("text") or "")]
    fresh = [m for m in msgs if not core.seen(ctx, "chat", m["post_id"])]
    from orchestrator.agents.inbox import mention

    others = mention.poll(ctx)  # упоминания меня другими — после моих @qwen (у тех приоритет)
    ctx.log.info(
        f"chat: {len(msgs)} с «{trigger}», {len(fresh)} новых" + (f"; упоминаний — {len(others)}" if others else "")
    )
    return fresh + others


def answer(ctx, msg, query: str) -> dict:
    """Ход chat.mm в сессии нужной работы: ответ — в тред; блок действий (ticket / do / fix / close / pause …) —
    проверка и рамки кодом, исполнители по порядку (_run_actions). Намерение решает модель, не шаблон фразы: до 03.12
    9 команд ловил регэксп ^…$ до модели — «закрой задачу» без ключа и «мои MR статус» мимо шаблона уходили модели,
    у которой этих действий не было."""
    from orchestrator.agents import capabilities as caps

    tgt = _target(ctx, msg, query)  # сессия нужной работы (MR / задача) — из ссылок, привязки треда или по смыслу
    ticket = resolve_ticket(ctx, query) or tgt.get("ticket", "")  # тикет → подсказать контекст задачи
    # форк сессии задачи (история работы, ~150 тыс. токенов) — только на вопросы «что/почему ты сделал»; остальное —
    # в сессии треда с карточкой работы от кода (аудит сессий 21.11: ответ в чате — 56% повтор, история не нужна)
    history = bool(tgt.get("warm")) and bool(HISTORY_Q.search(query))
    card = "" if history or not (tgt.get("mr") or ticket) else _card(ctx, tgt, ticket)
    prompt = prompts.render(
        "chat.mm",
        ticket=prompts.block(prompts.render("chat.ticket", ticket=ticket)) if ticket else "",
        thread=_thread_block(ctx, msg),
        where=prompts.block(tgt.get("where", "")) + card + _ride_facts(ctx, msg, query) + _aw().facts_block(ctx, query),
        actions=caps.hints("mm"),
        query=query,
    )
    text, acts, broken = actions(_turn(ctx, msg, prompt, tgt if history else None))
    if broken:
        # 02.12 adas-aw: в тред ушло «заведу задачу» без задачи. Битый блок — сбой хода, как любой другой: текст с
        # обещанием не шлём, повтор хода (inbox.chat_attempts), исчерпали — «не получилось (N попытки): …» в тред
        raise ValueError("блок действий не разобран (битый JSON) — действие не выполнено")
    from orchestrator.agents.inbox import act

    said = text  # слова модели — до метки «по работе» (27.11: метка с ключом задачи глушила кодовое «взял»)
    text = act.with_label(text, tgt.get("label", "") if tgt.get("key") else "")  # ответ из сессии работы — с меткой
    if acts:  # модель просит действий оркестратора: тикет / задача в работу / правка / фон — по порядку
        return _run_actions(ctx, msg, query, text, acts, tgt, said=said)
    if unbacked_claim(text):
        ctx.log.warn(f"chat {msg['post_id']}: ответ заявляет действие без действия — помечаю")
        text = UNBACKED_NOTE + text
    return {"post": msg["post_id"], "chars": _reply(ctx, msg, text or "(пустой ответ — переспроси)")}


def _mention_reply(ctx, msg) -> dict:
    """Ход по упоминанию (inbox/mention); сорвался — копленные строки хода не публикуем."""
    from orchestrator.agents.inbox import mention, status

    if msg.get("dm") and msg.get("context"):  # личка: её последние сообщения
        thread = prompts.block(prompts.render("chat.thread", posts="\n".join(msg["context"])))
    else:
        thread = _thread_block(ctx, msg)
    try:
        return mention.handle(ctx, msg, msg["text"].strip(), thread)
    except BaseException:
        status.drop(msg)  # копленное не публикуем: повтор / пометка решат ниже
        raise


def _handle_mention(ctx, msg) -> dict:
    """Меня упомянул другой — отвечаю, только если явно помогу. Сбой — повтор (inbox.chat_attempts), потом
    пометка и «❗ к тебе»."""
    from orchestrator.agents.inbox import act, sessions

    try:
        return _mention_reply(ctx, msg)
    except sessions.GitlabDown as e:
        # 27.11 (ревью): сеть лежит ~09–13 каждый день — не попытка; иначе через 3 мин пост помечался без ответа и ❗
        raise SkipItem(f"{msg['post_id']}: {e}") from e
    except Exception as e:  # noqa: BLE001 — не крутим ход каждую минуту: chat_attempts, потом пометка
        n = int(ctx.ledger.get_state(f"chat.attempts.{msg['post_id']}", "0") or 0) + 1
        if not ctx.dry_run:
            ctx.ledger.set_state(f"chat.attempts.{msg['post_id']}", str(n))
            if n >= int(ctx.settings.get("inbox.chat_attempts", 3)):
                core.mark(ctx, "chat", msg["post_id"])
                # не теряем молча: упоминание коллеги / личка — к тебе (как follow._ask)
                core.to_human(
                    ctx,
                    "упоминание",
                    act.thread_link(ctx, msg),
                    f"{_short(msg.get('text', ''), 120)} (не разобрал: {type(e).__name__})",
                    once=f"mention:{msg['post_id']}",
                )
        raise SkipItem(f"{msg['post_id']}: упоминание не разобрано ({type(e).__name__}: {e})"[:200]) from e


@registry.agent("chat.handle_one")
def handle_one(ctx, msg):
    if msg.get("from_other"):  # меня упомянул другой (inbox/mention)
        return _handle_mention(ctx, msg)
    query = _query(ctx, msg)
    if not query:
        raise SkipItem(f"{msg['post_id']}: пустой запрос")
    from orchestrator.agents.inbox import status

    status.begin(ctx, msg)  # 👀 и «Смотрю…»; строки действий хода — в один ответ (inbox/status)
    try:
        out = answer(ctx, msg, query)
    except SkipItem:
        status.drop(msg)
        raise
    except Exception as e:  # noqa: BLE001 — сообщение не теряем, но и не крутим ход модели каждую минуту
        status.drop(msg)
        _give_up_after(ctx, msg, query, e)
        raise
    if status.active(msg):  # ход без итогового текста (одни действия) — их строки одним сообщением
        out["chars"] = status.finish(ctx, msg, "")
    if "chars" in out:
        core.mark(ctx, "chat", msg["post_id"])  # помечаем только когда реально ответили (dry — нет)
        ctx.ledger.audit(
            "chat.reply", msg["post_id"], "ok" if not ctx.dry_run else "dry", query[:60], run_id=ctx.run_id
        )
    return out


def _give_up_after(ctx, msg, query: str, err: Exception) -> None:
    """Сбой на сообщении — сразу в тред (молчать нельзя: «@qwen» ждёт ответа). Первый сбой: ошибка и «попробую
    ещё раз» (следующий тик повторит); после inbox.chat_attempts (3) — сообщение помечено, итоговая ошибка.
    Иначе ход модели раз в минуту с приоритетом, бесконечно и молча."""
    if ctx.dry_run:
        return
    key = f"chat.attempts.{msg['post_id']}"
    n = int(ctx.ledger.get_state(key, "0") or 0) + 1
    ctx.ledger.set_state(key, str(n))
    limit = int(ctx.settings.get("inbox.chat_attempts", 3))
    why = f"{type(err).__name__}: {str(err)[:300]}"
    if n >= limit:  # промежуточные сбои молчат (заглушка «Смотрю…» и 👀 остаются), итог — один ответ и ❌
        core.mark(ctx, "chat", msg["post_id"])
        from orchestrator.agents.inbox import status

        status.finish(ctx, msg, f"не получилось ({n} попытки): {why}", ok=False)


@queue.handler(WORK_KIND)
def run_queued(ctx, msg) -> dict:
    """Ход из очереди work: фоновая задача (chat.mm_background) в той же сессии треда, итог — в тред."""
    task = msg.get("bg_task") or _query(ctx, msg)
    text, acts, _broken = actions(_turn(ctx, msg, prompts.render("chat.mm_background", task=task)))
    from orchestrator.agents.capabilities import Call
    from orchestrator.agents.inbox.mm_actions import _take_attach

    for a in acts:  # фон действий не ставит — только вложения своих файлов (графики, выгрузки бэгов)
        if a.get("attach"):
            _take_attach(ctx, Call(arg=a["attach"], msg=msg))
    chars = _reply(ctx, msg, text)
    ctx.ledger.audit("chat.reply", msg["post_id"], "ok" if not ctx.dry_run else "dry", task[:60], run_id=ctx.run_id)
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
