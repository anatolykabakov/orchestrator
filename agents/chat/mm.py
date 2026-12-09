"""agents/chat/mm — чат Mattermost (пайплайн chat): ИИ-ассистент по моим @qwen в любом канале; упоминания меня другими —
agents/chat/mention (отвечает, только если явно поможет, в нужной сессии).

Беседа треда — одна сессия opencode (ключ в ledger), резюмится между сообщениями: можно подключиться
`opencode -s <id> --continue`. Вопрос — ответ сразу (приоритет на слот модели). Остальное решает модель по смыслу,
слов-триггеров нет: в конце ответа блок ```json {"actions": [...]}``` (agents/chat/actions), оркестратор выполняет по
порядку: background — «взял», ход chat.mm_background в очереди work, итог в тред; ticket — пересказ треда → тикет
на меня, сессия треда становится сессией задачи; do <ключ> — пайплайн task по моему тикету, по итогу ссылки на MR.

Поток: poll (мои @qwen + упоминания) → handle_one: запрос → 👀 → answer (цель, ход chat.mm, действия) → пометка.

Правила — в порядке проверки:
* команда — только моя @qwen; посты самого демона (уведомления, дайджест, подпись ИИ) — не команды;
* дедуп chat по post_id; пустой запрос — пропуск;
* ход — orc-chat (чтение + MCP, bash по белому списку): с целью — форк её сессии, основную не засоряем;
* блок действий не разобран — сбой хода, обещание без действия в тред не уходит; заявил действие без блока —
  помечаем ответ;
* действия — проверка и рамки автономии кодом (agents/chat/actions, act.policy), не шаблоном фразы;
* сбой — сразу в тред «попробую ещё»; после inbox.chat_attempts — пометка и итоговая ошибка; сеть GitLab лежит —
  не попытка;
* пометка chat — только когда реально ответили; dry — ответ в лог, тикет не заводится.
"""

from __future__ import annotations

import collections

from orchestrator.core.errors import SkipItem
from orchestrator.agents.shared import prompts
from orchestrator.agents.shared.session import resolve_ticket

from orchestrator.agents.shared import inbox, status
from orchestrator.agents.work import queue
from orchestrator.agents.chat.actions import UNBACKED_NOTE, actions, run_actions, unbacked_claim
from orchestrator.agents.chat.mm_base import WORK_KIND, from_daemon, query_of, short, chat_turn
from orchestrator.agents.chat.mm_context import HISTORY_Q, work_card, ride_facts, target_of, thread_block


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
    msgs = [m for m in msgs if not from_daemon(m.get("text") or "")]
    fresh = [m for m in msgs if not inbox.seen(ctx, "chat", m["post_id"])]
    from orchestrator.agents.chat import mention

    others = mention.poll(ctx)  # упоминания меня другими — после моих @qwen (у тех приоритет)
    ctx.log.info(
        f"chat: {len(msgs)} с «{trigger}», {len(fresh)} новых" + (f"; упоминаний — {len(others)}" if others else "")
    )
    return fresh + others


def answer(ctx, msg, query: str) -> dict:
    """Ход chat.mm в сессии нужной работы: ответ — в тред; блок действий (ticket / do / fix / close / pause …) —
    проверка и рамки кодом, исполнители по порядку (actions.run_actions). Намерение решает модель, не шаблон фразы: до 03.12
    9 команд ловил регэксп ^…$ до модели — «закрой задачу» без ключа и «мои MR статус» мимо шаблона уходили модели,
    у которой этих действий не было."""
    from orchestrator.agents.shared import capabilities as caps
    from orchestrator.agents.chat import aw

    tgt = target_of(ctx, msg, query)  # сессия нужной работы (MR / задача) — из ссылок, привязки треда или по смыслу
    ticket = resolve_ticket(ctx, query) or tgt.get("ticket", "")  # тикет → подсказать контекст задачи
    # форк сессии задачи (история работы, ~150 тыс. токенов) — только на вопросы «что/почему ты сделал»; остальное —
    # в сессии треда с карточкой работы от кода (аудит сессий 21.11: ответ в чате — 56% повтор, история не нужна)
    history = bool(tgt.get("warm")) and bool(HISTORY_Q.search(query))
    card = "" if history or not (tgt.get("mr") or ticket) else work_card(ctx, tgt, ticket)
    prompt = prompts.render(
        "chat.mm",
        ticket=prompts.block(prompts.render("chat.ticket", ticket=ticket)) if ticket else "",
        thread=thread_block(ctx, msg),
        where=prompts.block(tgt.get("where", "")) + card + ride_facts(ctx, msg, query) + aw.facts_block(ctx, query),
        actions=caps.hints("mm"),
        query=query,
    )
    text, acts, broken = actions(chat_turn(ctx, msg, prompt, tgt if history else None))
    if broken:
        # 02.12 adas-aw: в тред ушло «заведу задачу» без задачи. Битый блок — сбой хода, как любой другой: текст с
        # обещанием не шлём, повтор хода (inbox.chat_attempts), исчерпали — «не получилось (N попытки): …» в тред
        raise ValueError("блок действий не разобран (битый JSON) — действие не выполнено")
    from orchestrator.agents.shared import act

    said = text  # слова модели — до метки «по работе» (27.11: метка с ключом задачи глушила кодовое «взял»)
    text = act.with_label(text, tgt.get("label", "") if tgt.get("key") else "")  # ответ из сессии работы — с меткой
    if not acts and unbacked_claim(text):
        ctx.log.warn(f"chat {msg['post_id']}: ответ заявляет действие без действия — помечаю")
        text = UNBACKED_NOTE + text
    # действия оркестратора (тикет / задача в работу / правка / фон) — по порядку, ответ и их строки — одним сообщением
    return run_actions(ctx, status.mm(msg), "mm", query, text, acts, tgt, said=said)


def _mention_reply(ctx, msg) -> dict:
    """Ход по упоминанию (agents/chat/mention); сорвался — копленные строки хода не публикуем."""
    from orchestrator.agents.chat import mention

    if msg.get("dm") and msg.get("context"):  # личка: её последние сообщения
        thread = prompts.block(prompts.render("chat.thread", posts="\n".join(msg["context"])))
    else:
        thread = thread_block(ctx, msg)
    try:
        return mention.handle(ctx, msg, msg["text"].strip(), thread)
    except BaseException:
        status.drop(status.mm(msg))  # копленное не публикуем: повтор / пометка решат ниже
        raise


def _handle_mention(ctx, msg) -> dict:
    """Меня упомянул другой — отвечаю, только если явно помогу. Сбой — повтор (inbox.chat_attempts), потом
    пометка и «❗ к тебе»."""
    from orchestrator.agents.shared import act
    from orchestrator.agents.chat import sessions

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
                inbox.mark(ctx, "chat", msg["post_id"])
                # не теряем молча: упоминание коллеги / личка — к тебе (как follow._ask)
                inbox.to_human(
                    ctx,
                    "упоминание",
                    act.thread_link(ctx, msg),
                    f"{short(msg.get('text', ''), 120)} (не разобрал: {type(e).__name__})",
                    once=f"mention:{msg['post_id']}",
                )
        raise SkipItem(f"{msg['post_id']}: упоминание не разобрано ({type(e).__name__}: {e})"[:200]) from e


def handle_one(ctx, msg):
    if msg.get("from_other"):  # меня упомянул другой (agents/chat/mention)
        return {"status": "mention", **(_handle_mention(ctx, msg) or {})}
    query = query_of(ctx, msg)
    if not query:
        raise SkipItem(f"{msg['post_id']}: пустой запрос")
    status.begin(ctx, status.mm(msg))  # 👀 и «Смотрю…»; строки действий хода — в один ответ (agents/shared/status)
    try:
        out = answer(ctx, msg, query)
    except SkipItem:
        status.drop(status.mm(msg))
        raise
    except Exception as e:  # noqa: BLE001 — сообщение не теряем, но и не крутим ход модели каждую минуту
        status.drop(status.mm(msg))
        _give_up_after(ctx, msg, query, e)
        raise
    if "chars" not in out:
        return {"status": "silent", **out}
    inbox.mark(ctx, "chat", msg["post_id"])  # помечаем только когда реально ответили (dry — нет)
    ctx.ledger.audit("chat.reply", msg["post_id"], "ok" if not ctx.dry_run else "dry", query[:60], run_id=ctx.run_id)
    return {"status": "replied", **out}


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
        inbox.mark(ctx, "chat", msg["post_id"])
        status.finish(ctx, status.mm(msg), f"не получилось ({n} попытки): {why}", ok=False)


@queue.handler(WORK_KIND)
def run_queued(ctx, p) -> dict:
    """Ход из очереди work: фоновая задача (chat.mm_background) в той же сессии треда, итог — в тред."""
    to = p["to"]
    msg = to["mm"]
    task = p.get("bg_task") or query_of(ctx, msg)
    text, acts, _broken = actions(chat_turn(ctx, msg, prompts.render("chat.mm_background", task=task)))
    for a in acts:  # фон действий не ставит — только вложения своих файлов (графики, выгрузки бэгов)
        if a.get("attach"):
            try:
                status.attach(ctx, to, a["attach"])
            except (ValueError, OSError) as e:
                text += f"\n\nне прикладываю: {e}"
    chars = status.finish(ctx, to, text)
    ctx.ledger.audit("chat.reply", msg["post_id"], "ok" if not ctx.dry_run else "dry", task[:60], run_id=ctx.run_id)
    return {"post": msg["post_id"], "chars": chars}


def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(
        f"chat готово: ответов={len(results)} | "
        + " ".join(f"{k}={v}" for k, v in collections.Counter(r.get("status", "?") for r in results).items())
    )
    return {"handled": len(results), "details": results}
