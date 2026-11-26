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

import json
import os
import re

from orchestrator.core import ForEach, Limit, Produce, registry
from orchestrator.core.errors import SkipItem
from orchestrator.services import identity, units
from orchestrator.agents import prompts
from orchestrator.agents.taskctx import READER, resolve_ticket, session_key

CHAT_AGENT = "orc-chat"  # deploy/opencode-agents.json: чтение + MCP, bash по белому списку
from orchestrator.agents.inbox import core, queue

WORK_KIND = "mm.chat"


@registry.agent("chat.poll")
def poll(ctx, _params):
    mm = ctx.services.mattermost
    if mm is None or not hasattr(mm, "poll_mentions"):
        ctx.log.info("chat: mattermost недоступен — пропуск")
        return []
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    if hasattr(mm, "search_error"):
        mm.search_error = ""
    msgs = mm.poll_mentions(
        trigger,
        limit=ctx.settings.get("chat.poll_limit", 20),
        channel_max_age_s=int(ctx.settings.get("chat.channel_max_age_h", 24)) * 3600,
    )
    if getattr(mm, "search_error", ""):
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


TASK_KIND = "task.run"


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

    limit = int(ctx.settings.get("session.rotate_tokens", 130_000) or 0)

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
    """Ответ в тред Mattermost — через шлюз эффекта (dry → лог, live → отправка → audit mm.reply)."""
    ctx.effect(
        "reply mattermost",
        msg["post_id"],
        lambda: ctx.services.mattermost.reply(msg["channel_id"], text, root_id=msg.get("root_id") or None),
        audit="mm.reply",
        detail=text[:80],
    )


def _reply(ctx, msg, text: str) -> int:
    text = text[: ctx.settings.get("chat.max_reply_chars", 8000)]
    _send(ctx, msg, text)
    return len(text)


CLOSE_CMD = re.compile(r"^\s*(?:закр(?:ой|ыть|ывай)|close)\s+(?:задачу\s+)?([A-Z][A-Z0-9]+-\d+)\s*[.!]?\s*$", re.I)


FAST_CMD = re.compile(
    r"^\s*(мои\s+задачи|мои\s+(?:mr|мр|мры|мр-ы)|что\s+ждёт\s+меня|что\s+ждет\s+меня|что\s+висит)\s*[?.!]?\s*$",
    re.I,
)
DESCRIBE_CMD = re.compile(r"^\s*опиши\s+(?:mr\s+|мр\s+)?(\S+![0-9]+|https?://\S+/merge_requests/\d+)\s*[.!]?\s*$", re.I)
DESCRIBE_KIND = "chat.describe"
DIGEST_CMD = re.compile(r"^\s*(?:digest|дайджест|статус)\s*[.!]?\s*$", re.I)
DIGEST_KIND = "chat.digest"
LESSONS_CMD = re.compile(r"^\s*прими\s+уроки\s+([A-Z][A-Z0-9]+-\d+)\s*[.!]?\s*$", re.I)
REJECT_LESSONS_CMD = re.compile(r"^\s*отклони\s+урок(?:и)?\s+([A-Z][A-Z0-9]+-\d+)(?:\s+(\d+))?\s*[.!]?\s*$", re.I)
REVIEW_CMD = re.compile(
    r"^\s*(?:в\s+ревью|переведи\s+в\s+ревью|to\s+review)\s+(?:задачу\s+)?([A-Z][A-Z0-9]+-\d+)\s*[.!]?\s*$", re.I
)


_ACT_BLOCK = re.compile(r"```json\s*(\{.*?\})\s*```", re.S)
MAX_ACTIONS = 3


_MR_REF = r"(?:mr\s+|мр\s+)?(\S*![0-9]+|https?://\S+/merge_requests/\d+)"
# «пауза !N [— почему]» / «поставь (на) паузу !N» / «поставь !N на паузу»; «сними паузу (с) !N» / «сними !N с паузы»
PAUSE_CMD = re.compile(
    r"^\s*(?:(?:пауза|поставь\s+(?:на\s+)?паузу)\s+(?:на\s+)?" + _MR_REF + r"|поставь\s+" + _MR_REF + r"\s+на\s+паузу)"
    r"\s*(?:[:—–-]\s*(.*?))?\s*[.!]?\s*$",
    re.I | re.S,
)
RESUME_CMD = re.compile(
    r"^\s*(?:(?:сними|убери)\s+паузу\s+(?:с\s+)?" + _MR_REF + r"|сними\s+" + _MR_REF + r"\s+с\s+паузы)\s*[.!]?\s*$",
    re.I,
)


def actions(text: str) -> tuple[str, list[dict], bool]:
    """Ответ модели → (текст человеку, действия по порядку, блок битый).
    Действия — последний блок ```json {"actions": [{"ticket": …}, {"do": "KEY"|"new"}, {"background": …}]}```
    в конце ответа: текст остаётся текстом (длинный markdown в JSON-строке qwen ломает), JSON — только короткие
    действия. Несколько в одном ходе — составные просьбы («заведи и сделай»)."""
    from orchestrator.agents import capabilities as caps

    keys = caps.names("mm")
    for m in reversed(list(_ACT_BLOCK.finditer(text))):
        rest = (text[: m.start()] + text[m.end() :]).strip()
        try:
            data = json.loads(m.group(1))
        except ValueError:
            if '"actions"' in m.group(1):
                return rest, [], True
            continue
        if not isinstance(data, dict) or "actions" not in data:
            continue
        acts = []
        for a in data.get("actions") or []:
            k = next((k for k in keys if isinstance(a, dict) and str(a.get(k) or "").strip()), "")
            if k:
                act = {k: " ".join(str(a[k]).split())}
                if k == "do" and a.get("change"):  # просьба меняет задачу — новый план, а не продолжение
                    act["change"] = True
                acts.append(act)
        return rest, acts[:MAX_ACTIONS], False
    return text, [], False


def _run_actions(
    ctx, msg, query: str, text: str, acts: list[dict], tgt: dict | None = None, said: str | None = None
) -> dict:
    """Действия по порядку через реестр возможностей (agents/capabilities: проверки — в коде, рамки автономии), потом текст в
    тред. «do: new» — ключ тикета, заведённого этим же блоком. Сбой до первого сделанного — исключение (повтор хода
    через chat_attempts); после — ошибка в тред, сделанное не повторяется."""
    from orchestrator.agents import capabilities as caps

    out = {"post": msg["post_id"], "actions": []}
    new = ""
    for a in acts:
        k, v = next(iter(a.items()))
        call = caps.Call(
            arg=v, owner=True, msg=msg, tgt=tgt or {}, query=query, new=new, out=out, change=bool(a.get("change")),
            said=text if said is None else said,
        )
        mode, why = caps.can(ctx, k, call, "mm")
        if mode in ("ask", "off"):  # рамки автономии: это действие решаешь ты сам
            _send(ctx, msg, f"не делаю «{k}»: {why}")
            out["actions"].append({k: {"refused": "autonomy"}})
            continue
        if mode == "no":
            _send(ctx, msg, f"не делаю «{k}»: {why}")
            out["actions"].append({k: {"refused": why}})
            continue
        try:
            r = caps.run(ctx, k, call, "mm")
            new = r.get("ticket") or new
        except Exception as e:
            if not out["actions"]:
                raise
            ctx.log.warn(f"chat {msg['post_id']}: действие {k} не прошло — {type(e).__name__}: {e}"[:300])
            _send(ctx, msg, f"не получилось ({k}: {_short(v, 60)}): {type(e).__name__}: {_short(str(e), 160)}")
            r = {"error": str(e)[:200]}
        out["actions"].append({k: r})
        out.update({x: y for x, y in r.items() if x != "post"})  # прежняя форма итога: ticket / queued / task
    if text:
        out["chars"] = _reply(ctx, msg, text)
    core.mark(ctx, "chat", msg["post_id"])
    return out


def _do(ctx, c) -> dict:
    """«do»: задача Jira в работу; «new» — тикет, заведённый этим же блоком."""
    key = c.new if c.arg.lower() == "new" else c.arg
    if key:
        return _take_task(ctx, c.msg, key, change=c.change, said=c.said)
    if ctx.dry_run and "draft" in c.out:  # dry: тикет — черновик, ключа нет; живьём взяли бы его
        ctx.log.info(f"[dry] would take new ticket «{c.out['draft'][:60]}» в работу")
        return {"dry_take": "new"}
    _send(ctx, c.msg, "не беру: тикет этим ходом не заведён — не знаю, какую задачу")
    return {"refused": c.arg}


def _channel_block(ctx, msg, mm) -> str:
    """Вызов — отдельное сообщение в канале («проанализируй проблему в чате»): контекст — лента канала до него
    (сообщения верхнего уровня за chat.channel_hours). 20.11: без неё бот выбрал сессию по каталогу (свой MR)
    вместо motion_planning из сообщений Даниила прямо над вызовом."""
    if not hasattr(mm, "channel_posts") or not msg.get("channel_id") or msg.get("dm"):
        return ""
    ts = float(msg.get("ts") or 0)
    at = ts / 1000.0 if ts > 1e11 else ts
    if not at:
        return ""
    hours = float(ctx.settings.get("chat.channel_hours", 3))
    try:
        posts = mm.channel_posts(msg["channel_id"], at - hours * 3600)
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"chat: лента канала не прочитана ({type(e).__name__})")
        return ""
    from orchestrator.services.disclosure import is_ai

    posts = [p for p in posts if p["at"] < at and p.get("root_id", p["post_id"]) == p["post_id"]]
    lines = [
        f"{'ассистент' if is_ai(p['text']) else p.get('author', '?')}: {' '.join(p['text'].split())[:800]}"
        for p in posts[-int(ctx.settings.get("chat.channel_posts", 15)) :]
    ]
    text = "\n".join(lines)
    cap = int(ctx.settings.get("chat.thread_chars", 8000))
    if len(text) > cap:
        text = "…" + text[-cap:]
    return prompts.block(prompts.render("chat.channel", posts=text)) if text else ""


def _thread_block(ctx, msg) -> str:
    """Тред, где позвали (сообщения до вызова): «что тут решили / по мотивам треда» — раньше модель видела
    только текст запроса (план, этап 1, A3). Последние сообщения, длина ограничена."""
    root = root_of(msg)
    mm = getattr(ctx.services, "mattermost", None)
    if root == msg["post_id"]:
        return _channel_block(ctx, msg, mm)
    try:
        posts = mm.thread(root) if hasattr(mm, "thread") else []
    except Exception as e:  # noqa: BLE001 — без треда ответ всё равно возможен
        ctx.log.info(f"chat: тред {root} не прочитан ({type(e).__name__})")
        return ""
    from orchestrator.services.disclosure import is_ai

    cap = int(ctx.settings.get("chat.thread_chars", 8000))
    lines = []
    for p in [p for p in posts if p["post_id"] != msg["post_id"]][-int(ctx.settings.get("chat.thread_posts", 30)) :]:
        who = "ассистент" if is_ai(p["text"]) else p.get("author", "?")
        lines.append(f"{who}: {' '.join(p['text'].split())[:800]}")
    text = "\n".join(lines)
    if len(text) > cap:
        text = "…" + text[-cap:]
    return prompts.block(prompts.render("chat.thread", posts=text)) if text else ""


HISTORY_Q = re.compile(
    r"(?i)почему|зачем|с какой стати|на каком основании|что (ты )?(сделал|поменял|правил|делал|менял)|как ты|"
    r"объясни|откуда (взял|это)|что было|по какой причине"
)


def _card(ctx, tgt: dict, ticket: str) -> str:
    """Карточка работы от кода (units.render: контекст, открытые пункты, события, треды) — вместо истории сессии."""
    from orchestrator.services import units

    u = ticket or units.unit(tgt.get("mr"))
    lines = units.render(ctx.ledger, u) if u else []
    return prompts.block(f"# КАРТОЧКА РАБОТЫ {u}\n" + "\n".join(lines)) if lines else ""


def answer(ctx, msg, query: str) -> dict:
    """Ход chat.mm в сессии нужной работы: ответ — в тред; блок действий (ticket / do / fix / background) —
    исполнители по порядку (_run_actions)."""
    if DIGEST_CMD.match(query):  # «digest» — сам юзкейс дайджеста (ходы сессий задач — долго): в очередь work
        wid = queue.enqueue(ctx, DIGEST_KIND, msg["post_id"], dict(msg))
        return {
            "post": msg["post_id"],
            "chars": _reply(
                ctx, msg, "собираю дайджест — пришлю сюда через пару минут" if wid else "дайджест уже собирается"
            ),
        }
    fast = FAST_CMD.match(query)
    if fast:  # «мои задачи / мои MR / что ждёт меня» — фактами из кода за секунды, без хода модели
        from orchestrator.services import facts

        if re.search(r"(?i)висит", fast.group(1)):  # открытые пункты всех работ (care/open_items)
            from orchestrator.agents.care.tickets.open_items import lines as open_lines

            text = "\n".join(["Висит (дн. · чей ход · что):"] + (open_lines(ctx.ledger, 30) or ["ничего"]))
        else:
            text = (
                facts.my_mrs(ctx.services.gitlab)
                if re.search(r"(?i)mr|мр", fast.group(1))
                else facts.my_tasks(ctx.ledger)
            )
        return {"post": msg["post_id"], "chars": _reply(ctx, msg, text)}
    desc = DESCRIBE_CMD.match(query)
    if desc:  # «опиши <MR>» — черновик описания моего MR (ход модели — в очереди work)
        wid = queue.enqueue(ctx, DESCRIBE_KIND, msg["post_id"], {**msg, "mr": desc.group(1)})
        return {
            "post": msg["post_id"],
            "chars": _reply(
                ctx, msg, "пишу описание по диффу и тикету — отвечу сюда" if wid else "описание уже пишется"
            ),
        }
    rej = REJECT_LESSONS_CMD.match(query)
    if rej:  # «отклони уроки ADAS-N» / «отклони урок ADAS-N 2» — вето на автоподтверждение уроков
        from orchestrator.agents.care.tickets.lessons import reject

        n = int(rej.group(2)) if rej.group(2) else None
        return {"post": msg["post_id"], "chars": _reply(ctx, msg, reject(ctx, rej.group(1).upper(), n))}
    lessons = LESSONS_CMD.match(query)
    if lessons:  # «прими уроки ADAS-N» — дописать предложения джобы lessons в скиллы
        from orchestrator.agents.care.tickets.lessons import accept

        return {"post": msg["post_id"], "chars": _reply(ctx, msg, accept(ctx, lessons.group(1).upper()))}
    to_review = REVIEW_CMD.match(query)
    if to_review:  # «в ревью ADAS-N» — ответ на вопрос analysis_review: решает код, не модель
        from orchestrator.agents.care.tickets.analysis_review import review_by_command

        return {"post": msg["post_id"], "chars": _reply(ctx, msg, review_by_command(ctx, to_review.group(1).upper()))}
    held = PAUSE_CMD.match(query) or RESUME_CMD.match(query)
    if held:  # «пауза !N» / «сними паузу !N» — пауза MR для gitlab-comments и fix-pipeline: решает код, не модель
        ref = next(g for g in held.groups()[:2] if g)
        why = (held.group(3) or "") if held.re is PAUSE_CMD else ""
        return {"post": msg["post_id"], **_take_hold(ctx, msg, f"{ref} {why}".strip(), {}, held.re is PAUSE_CMD)}
    close = CLOSE_CMD.match(query)
    if close:  # «закрой ADAS-N» — ответ на вопрос jira_close «закрыть?»: решает код, не модель
        from orchestrator.agents.care.tickets.close import close_by_command

        return {"post": msg["post_id"], "chars": _reply(ctx, msg, close_by_command(ctx, close.group(1).upper()))}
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
        ctx.log.warn(f"chat {msg['post_id']}: блок действий не разобран (битый JSON) — только текст")
    from orchestrator.agents.inbox import act

    said = text  # слова модели — до метки «по работе» (27.11: метка с ключом задачи глушила кодовое «взял»)
    text = act.with_label(text, tgt.get("label", "") if tgt.get("key") else "")  # ответ из сессии работы — с меткой
    if acts:  # модель просит действий оркестратора: тикет / задача в работу / правка / фон — по порядку
        return _run_actions(ctx, msg, query, text, acts, tgt, said=said)
    if unbacked_claim(text):
        ctx.log.warn(f"chat {msg['post_id']}: ответ заявляет действие без действия — помечаю")
        text = UNBACKED_NOTE + text
    return {"post": msg["post_id"], "chars": _reply(ctx, msg, text or "(пустой ответ — переспроси)")}


# 23.11 appware!376: «Снял паузу — задача снова в работе демона» — ход чата ничего не вызвал (инструмента паузы не
# было), пауза осталась. Чат сам состояние оркестратора не меняет: заявление о сделанном без блока actions — ложное
_CLAIM = re.compile(
    r"(?:^|[\s(«—–-])(?:снял|сняла|поставил|поставила|закрыл|закрыла|смержил|влил|запушил|перезапустил|"
    r"возобновил|запустил|отменил|удалил)\b[^.\n]{0,60}?(?:пауз|задач|тикет|MR|мр|!\d|очеред|работ|ветк|пайплайн)",
    re.I,
)
UNBACKED_NOTE = "⚠️ _в этом ходе действий не выполнялось — то, что ниже названо сделанным, не сделано; попроси явно_\n\n"


def unbacked_claim(text: str) -> bool:
    """Ответ без действий заявляет сделанное над оркестратором/GitLab (снял паузу, закрыл тикет…)."""
    return bool(_CLAIM.search(text or ""))


def _ride_facts(ctx, msg, query: str) -> str:
    """Тред про накатную ветку (ветка в сообщении или в корне треда — пост «Сборка на накат») → факты о ней кодом:
    коммиты против master в обе стороны, пины против master и прошлого наката, открытые MR в ветку. 17.11:
    «саммари ветки против мастера» модель сравнила с точкой ответвления (19 коммитов master не заметила) и
    сказала «парковки нет», не увидев открытый MR парковки в ветку."""
    from orchestrator.agents.inbox import ride_pin

    branch = ride_pin.branch_of(query)
    if not branch and root_of(msg) != msg["post_id"]:
        mm = getattr(ctx.services, "mattermost", None)
        try:
            posts = mm.thread(root_of(msg)) if hasattr(mm, "thread") else []
        except Exception:  # noqa: BLE001
            posts = []
        branch = ride_pin.branch_of(*[p["text"] for p in posts[:1]])
    if not branch:
        return ""
    try:
        return prompts.block(ride_pin.facts(ctx, branch))
    except Exception as e:  # noqa: BLE001 — без фактов ответ всё равно возможен
        ctx.log.info(f"chat: факты о {branch} не собраны ({type(e).__name__}: {str(e)[:120]})")
        return ""


def _make_ticket(ctx, msg, query: str) -> dict:
    """Тред → тикет на меня; сессия треда — сессия задачи; в тред ссылка."""
    root = os.path.expanduser(ctx.settings.get("chat.root", "~") or "~")
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    skey = thread_key(msg)
    resume = ctx.ledger.get_state(skey, "") or ""
    data, sid = ctx.services.opencode.run_json(
        prompts.render("inbox.ticket_from_thread", query=query),
        cwd=root,
        resume=resume,
        agent=READER,
        stream_path=os.path.join(tracedir, f"oc-ticket-{ctx.run_id}.jsonl"),
    )
    sid = sid or resume
    if sid and not ctx.dry_run:
        ctx.ledger.set_state(skey, sid)
    data = data if isinstance(data, dict) else {}
    summary = " ".join(str(data.get("summary") or "").split())[:200]
    description = str(data.get("description") or "").strip()[:20000]
    if not summary:  # сбой хода — через inbox.chat_attempts: ответ в тред, повтор, потом пометка
        raise RuntimeError("пересказ треда для тикета не разобран (нет summary в JSON)")
    project = ctx.settings.get("inbox.ticket_project", "ADAS") or "ADAS"
    itype = ctx.settings.get("inbox.ticket_type", "Task") or "Task"
    if ctx.dry_run:
        dest = os.path.join(tracedir, f"oc-ticket-{ctx.run_id}.md")
        os.makedirs(tracedir, exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(f"{project} / {itype}\n# {summary}\n\n{description}\n")
        ctx.log.info(f"[dry] would create jira {project}/{itype} «{summary}» — черновик → {dest}")
        return {"post": msg["post_id"], "draft": summary}
    jira = ctx.services.jira
    if jira is None or not hasattr(jira, "create"):
        # не SkipItem: он шёл мимо счётчика попыток (chat_attempts) — 13.11 ход чата повторялся каждый тик 3 часа
        # (аудит сессий 21.11); исключение — повтор с лимитом, потом пометка
        raise RuntimeError("Jira недоступна — тикет заведу следующим тиком")
    extra = ctx.settings.get("inbox.ticket_fields", {}) or {}  # обязательные поля проекта (ADAS: Team)
    key = (
        jira.create(project, itype, summary, description, extra=extra)
        if extra
        else jira.create(project, itype, summary, description)
    )
    if not key:
        raise RuntimeError("Jira не вернула ключ тикета")
    core.mark(ctx, "chat", msg["post_id"])  # тикет заведён — повтор не должен завести второй
    ctx.ledger.audit("inbox.ticket", key, "ok", f"{msg['post_id']} {summary[:60]}", run_id=ctx.run_id)
    assigned = ""
    if hasattr(jira, "assign"):
        try:
            jira.assign(key, identity.login())
            assigned = "на тебя"
        except Exception as e:  # noqa: BLE001 — тикет есть, назначение вторично
            ctx.log.warn(f"{key}: не назначился ({type(e).__name__}: {e})"[:200])
    # сессию треда задаче НЕ отдаём: задача стартует со своей сессии, контекст треда — в описании тикета (пересказ
    # уже сделан этим ходом). Аудит сессий 21.11: план ADAS-54796 стартовал со 172 тыс. токенов истории треда
    # (петли 13.11), реализация — с 211 тыс.
    url = f"{identity.jira_url().rstrip('/')}/browse/{key}"
    text = f"Завёл задачу [{key}]({url}) {assigned or '(назначь на себя — не назначилась)'}: {summary}"
    _send(ctx, msg, text)
    return {"post": msg["post_id"], "ticket": key}


def _target(ctx, msg, query: str) -> dict:
    """Сессия для @qwen: ссылка в сообщении/треде → привязка треда → ход по каталогу (chat.route, по умолч. вкл).
    → {key, skey, mr, ticket, label, where, warm}. Холодная сессия задачи (ещё не открыта) — ход в треде с
    подсказкой «связано с …»: восстановление контекста — минуты, чат так долго не ждёт."""
    from orchestrator.agents.inbox import mention, sessions

    root = root_of(msg)
    try:
        cat, index = sessions.catalog(ctx)
        # привязка треда — подсказка, а не решение: следующий вопрос в треде бывает о другом (20.11: тред, где бот
        # ответил про LMB!182, спросили про motion_planning — привязка снова увела в LMB!182)
        key = sessions.resolve(ctx, msg, mention.thread_posts(ctx, msg), index, bind=False)
        b = sessions.bound(ctx, msg.get("root_id") or msg["post_id"])
        b = b if b in index else ""
        if not key and not (index and ctx.settings.get("chat.route", True)):
            key = b
        elif not key:
            key = str(
                sessions.route(
                    ctx,
                    ctx.services.opencode,
                    who="владелец",
                    thread=_thread_block(ctx, msg),
                    query=query,
                    cat=cat,
                    owner=True,
                    bound_to=b,
                ).get("session")
                or ""
            ).strip()
    except Exception as e:  # noqa: BLE001 — без выбора сессии отвечаем в треде, как раньше
        ctx.log.info(f"chat: сессия не выбрана ({type(e).__name__}: {e})"[:200])
        index, key = {}, ""
    tgt = sessions.target(index, key, msg)
    mr, ticket = tgt["mr"], tgt["ticket"]
    tgt["warm"] = bool(tgt["key"]) and bool(ctx.ledger.get_state(tgt["skey"], ""))
    if mr or ticket:
        tgt["where"] = prompts.render(
            "chat.where",
            what=(
                f"MR {mr['id']} «{mr.get('title', '')}» (ветка " f"{mr.get('branch', '')})"
                if mr
                else f"задача {ticket}"
            )
            + (f", тикет {ticket}" if mr and ticket else ""),
            warm="" if tgt["warm"] else " " + prompts.text("chat.where_cold").strip(),
        )
    else:
        tgt["where"] = ""
    sessions.remember_thread(ctx, root, text=_query(ctx, msg), session=tgt["key"] or f"thread:{root}")
    if mr or ticket:  # тред по моей работе — слежу за ним (inbox/follow): что пишут без @ — в карточку
        from orchestrator.services import units
        from orchestrator.agents.inbox import follow

        follow.follow(ctx, root, units.unit(mr, ticket), msg.get("channel_id", ""))
    return tgt


def _take_wait(ctx, msg, what: str, tgt: dict, add: bool, new: str = "") -> dict:
    """«ждём …» — пререквизит задачи разговора (care/open_items: тип по тексту — MR, релиз, пакет, заезд, ответ);
    «дождались …» — закрыть подходящий (или единственный открытый) и, если больше нечего ждать, продолжить задачу."""
    from orchestrator.services import units
    from orchestrator.agents.care.tickets import open_items as OI

    unit = new or tgt.get("ticket") or (units.unit(tgt["mr"]) if tgt.get("mr") else "")
    if not unit:
        _send(ctx, msg, "не понял, к какой задаче — назови её (ADAS-N) или MR")
        return {"refused": what}
    if add:
        rows = OI.from_needs(ctx, unit, what, source="chat")
        _send(
            ctx,
            msg,
            f"записал в {unit}: ждём — " + "; ".join(r["what"] for r in rows) if rows else f"в {unit} это уже ждём",
        )
        return {"unit": unit, "added": len(rows)}
    opened = OI.open_list(ctx.ledger, unit, OI.OTHERS)
    words = {w for w in what.lower().split() if len(w) > 3}
    hit = [p for p in opened if p["ref"].lower() in what.lower() or words & set(p["what"].lower().split())]
    hit = hit or (opened if len(opened) == 1 else [])
    if not hit:
        _send(ctx, msg, f"в {unit} не нашёл, что закрыть: ждём — " + ("; ".join(p["what"] for p in opened) or "ничего"))
        return {"unit": unit, "closed": 0}
    for p in hit:
        OI.close(ctx, unit, p["id"], f"по твоей отметке: {what[:80]}")
    resumed = OI.maybe_resume(ctx, unit, [p["what"] for p in hit])
    _send(
        ctx,
        msg,
        f"отметил в {unit}: дождались — "
        + "; ".join(p["what"] for p in hit)
        + (" — продолжение задачи в очереди" if resumed else ""),
    )
    return {"unit": unit, "closed": len(hit), "resumed": resumed}


def _fix_mr(ctx, msg, what: str, tgt: dict) -> dict | None:
    """Разговор о задаче, а правка — в MR: MR из текста правки / сообщения («в !182») среди моих MR, иначе
    единственный открытый MR задачи (11:44: «доделай ADAS-52713» → правка в !182 отклонена «не понял, в каком MR»)."""
    from orchestrator.agents.inbox import sessions

    try:
        _, index = sessions.catalog(ctx)
    except Exception:  # noqa: BLE001
        return None
    key = ""
    for text in (what, msg.get("text", "")):  # сначала текст правки (там MR), потом сообщение (там часто тикет)
        key = sessions.match(index, text)
        if key.startswith("mr:"):
            return index[key]["mr"]
    ticket = tgt.get("ticket") or (index.get(key) or {}).get("ticket", "")
    mrs = [v["mr"] for k, v in index.items() if k.startswith("mr:") and ticket and v.get("ticket") == ticket]
    return mrs[0] if len(mrs) == 1 else None


def _take_hold(ctx, msg, what: str, tgt: dict, on: bool) -> dict:
    """«pause» / «resume»: пауза на мой MR — gitlab-comments и fix-pipeline его не трогают, пока не сниму.
    MR — из текста (!N, ссылка) среди моих, иначе MR разговора / единственный MR задачи."""
    from orchestrator.agents.inbox import hold

    mr = _fix_mr(ctx, msg, what, {}) if re.search(r"![0-9]+|merge_requests/[0-9]+", what) else None
    mr = mr or tgt.get("mr") or _fix_mr(ctx, msg, what, tgt)
    if not (mr and mr.get("mine") is True):
        _send(ctx, msg, "не понял, какой мой MR " + ("поставить на паузу" if on else "снять с паузы") + " — назови !N")
        return {"refused": what}
    name = mr["id"].rsplit("/", 1)[-1]
    if on:
        why = re.sub(r"\S*![0-9]+|https?://\S+/merge_requests/\d+", "", what).strip(" :—–-") or "по просьбе"
        hold.pause(ctx, mr["id"], why, (msg or {}).get("author") or "владелец")
        _send(ctx, msg, f"поставил на паузу {name}: {why} — комменты и пайплайн не трогаю, пока не снимешь")
    else:
        was = hold.resume(ctx, mr["id"])
        _send(
            ctx,
            msg,
            f"снял паузу с {name} (была: {was.get('who') or '?'} — {was.get('why') or '?'})"
            if was
            else f"на {name} паузы нет",
        )
    core.mark(ctx, "chat", msg["post_id"])
    return {"hold": mr["id"], "on": on}


def _take_fix(ctx, msg, what: str, tgt: dict) -> dict:
    """«fix»: правка в моём MR этого разговора — очередь work (сборка, push), итог «Сделал: … коммит» в тред."""
    from orchestrator.agents.inbox import act

    from orchestrator.agents.inbox import ride_pin

    ride = ride_pin.branch_of(what, msg.get("text", ""))
    if ride and not re.search(r"![0-9]+|merge_requests/[0-9]+", what):
        _send(ctx, msg, f"не беру правку в MR: {ride} — накатная ветка, не MR (пин пакета туда — действие pin)")
        return {"refused": what}
    mr = tgt.get("mr") or _fix_mr(ctx, msg, what, tgt)
    if not (mr and mr.get("mine") is True):
        _send(ctx, msg, "не беру правку: не понял, в каком моём MR — назови его (!N или ссылку)")
        return {"refused": what}
    wid = act.queue_work(
        ctx,
        msg["post_id"],
        [{"n": 1, "task": what, "to": act.to_mm(msg)}],
        skey=tgt["skey"],
        ticket=tgt.get("ticket", ""),
        mr=mr,
    )
    if wid:
        _send(ctx, msg, f"взял правку в {mr['id'].rsplit('/', 1)[-1]}: {_short(what)} — коммит пришлю сюда")
    core.mark(ctx, "chat", msg["post_id"])
    return {"post": msg["post_id"], "fix": mr["id"], "queued": wid}


def _take_pin(ctx, msg, what: str) -> dict:
    """«pin»: пакеты в накатную ветку adcu (test/* | temp/*) — только conanfile, граф conan до push (ride_pin).
    Ветка — из действия, сообщения или треда («в ветку из поста»)."""
    from orchestrator.agents.inbox import ride_pin

    texts = [what, msg.get("text", "")]
    if not ride_pin.branch_of(*texts):
        mm = getattr(ctx.services, "mattermost", None)
        try:
            texts += [p["text"] for p in (mm.thread(root_of(msg)) if hasattr(mm, "thread") else [])]
        except Exception as e:  # noqa: BLE001
            ctx.log.info(f"chat: тред {root_of(msg)} не прочитан ({type(e).__name__})")
    branch = ride_pin.branch_of(*texts)
    refs = ride_pin.refs_of(what) or ride_pin.refs_of(msg.get("text", ""))
    if not (branch and refs):
        _send(ctx, msg, "не пиную: нужны накатная ветка (test/… или temp/…) и пакет `имя/версия@atom/канал`")
        return {"refused": what}
    r = ride_pin.pin(ctx, branch, refs, ref=f"{ride_pin.PROJECT}@{branch}")
    if r.get("refused"):
        _send(ctx, msg, f"не закинул в {branch}: {r['refused']}")
    elif r.get("ok"):
        lines = "\n".join(f"- `{d}`" for d in r["done"])
        _send(
            ctx,
            msg,
            f"Закинул в `{branch}` (adcu_soc_sw, только conanfile, граф conan собрался), коммит {r['sha']}:\n{lines}",
        )
    core.mark(ctx, "chat", msg["post_id"])
    return {"post": msg["post_id"], "pin": branch, **{k: v for k, v in r.items() if k != "done"}}


def _take_ride_update(ctx, msg, what: str) -> dict:
    """«ride_update»: влить master в накатную ветку (ride_pin.update); ветка — из действия, сообщения или треда."""
    from orchestrator.agents.inbox import ride_pin

    texts = [what, msg.get("text", "")]
    if not ride_pin.branch_of(*texts):
        mm = getattr(ctx.services, "mattermost", None)
        try:
            texts += [p["text"] for p in (mm.thread(root_of(msg)) if hasattr(mm, "thread") else [])]
        except Exception as e:  # noqa: BLE001
            ctx.log.info(f"chat: тред {root_of(msg)} не прочитан ({type(e).__name__})")
    branch = ride_pin.branch_of(*texts)
    if not branch:
        _send(ctx, msg, "не обновляю: не нашёл накатную ветку (test/… или temp/…)")
        return {"refused": what}
    r = ride_pin.update(ctx, branch, ref=f"{ride_pin.PROJECT}@{branch}")
    _send(ctx, msg, ride_pin.update_text(branch, r))
    core.mark(ctx, "chat", msg["post_id"])
    return {"post": msg["post_id"], "ride_update": branch, **{k: v for k, v in r.items() if k != "kept"}}


WHEN_READY = re.compile(r"когда\s+(?:будет\s+|станет\s+)?готов|как\s+(?:только\s+)?(?:будет\s+)?готов|после\s+гейта", re.I)


def _take_ride_merge(ctx, msg, what: str, tgt: dict) -> dict:
    """«ride_merge»: мой MR adcu — в ветку накатного бота (care/ride_bot). Пост есть и до дедлайна успеваем —
    задание сейчас; иначе — пометка «катать в ближайший накат», джоба ride-bot докинет на следующий пост."""
    from orchestrator.agents.care.ride import ride_bot

    mr = _ride_mr(ctx, what or msg.get("text", ""), tgt)
    if not mr:
        _send(ctx, msg, "не понял, какой мой MR adcu катать — назови ADAS-N или !N")
        return {"refused": what}
    found = re.search(r"[A-Z][A-Z0-9]+-\d+", f"{what} {mr.get('title', '')}")
    key = tgt.get("ticket") or (found.group(0) if found else mr["id"])
    if WHEN_READY.search(f"{what} {msg.get('text', '')}"):  # «…в накат, когда будет готов»
        ride_bot.when_ready(ctx, key, mr, mr.get("title", ""))
        _send(ctx, msg, f"{key}: катаю, когда гейт формулы позеленеет — {mr['id'].rsplit('/', 1)[-1]} в ближайший накат")
        core.mark(ctx, "chat", msg["post_id"])
        return {"post": msg["post_id"], "ride_when_ready": key}
    post = ride_bot.latest_post(ctx)
    c = {"key": key, "mr": mr, "desc": mr.get("title", ""), "owner": True}
    bg = units.get(ctx.ledger, key, "bag_gate") or {}
    if not bg.get("ready"):  # накат дорогой: катаю по твоей просьбе, но говорю, что на свежих бегах не проверено
        _send(
            ctx,
            msg,
            f"на свежих бегах {key} не проверен ({bg.get('offline') or 'проверки не было'}) — катаю по твоей просьбе",
        )
    if post and ride_bot.minutes_left(post["ts"], post["deadline"]) >= ride_bot.BUILD_MIN:
        wid = ride_bot.queue_merge(ctx, post, c, reply_to={"channel": msg.get("channel_id"), "root": root_of(msg)})
        _send(
            ctx,
            msg,
            f"взял: {mr['id'].rsplit('/', 1)[-1]} → `{post['branch']}` до {post['deadline'] or 'конца дня'} — "
            "проверю сборку adcu, тесты и что чужие ноды и пины не тронуты; итог — в тред бота",
        )
        core.mark(ctx, "chat", msg["post_id"])
        return {"post": msg["post_id"], "ride_merge": post["branch"], "queued": wid}
    ride_bot.want(ctx, key, mr, mr.get("title", ""), owner=True)
    _send(
        ctx, msg, f"поста наката сейчас нет (или дедлайн прошёл) — {key} докину в ближайший накат, с теми же проверками"
    )
    core.mark(ctx, "chat", msg["post_id"])
    return {"post": msg["post_id"], "ride_want": key}


def _ride_mr(ctx, text: str, tgt: dict) -> dict | None:
    """Мой открытый MR adcu: !N из текста, MR разговора или единственный MR adcu тикета (fail-closed: mine)."""
    from orchestrator.agents.inbox import ride_pin

    gl = ctx.services.gitlab
    m = re.search(r"!(\d+)|merge_requests/(\d+)", text or "")
    if m:
        mid = f"{ride_pin.PROJECT}!{m.group(1) or m.group(2)}"
        mr = next((x for x in gl.open_mrs() if x["id"] == mid), None)
        return mr if mr and mr.get("mine") is True else None
    if (tgt.get("mr") or {}).get("project") == ride_pin.PROJECT and tgt["mr"].get("mine") is True:
        return tgt["mr"]
    found = re.search(r"[A-Z][A-Z0-9]+-\d+", text or "")
    key = found.group(0) if found else tgt.get("ticket", "")
    mrs = [
        x
        for x in gl.open_mrs()
        if x.get("project") == ride_pin.PROJECT
        and key
        and key in x.get("title", "") + x.get("branch", "")
        and x.get("mine") is True
    ]
    return mrs[0] if len(mrs) == 1 else None


def queue_task(ctx, msg, key: str, request: str):
    """Задание task.run по тикету с готовым запросом (упоминание: «<автор> в треде просит: …»); итог — в тред."""
    return queue.enqueue(
        ctx,
        TASK_KIND,
        f"{key}#{msg['post_id']}",
        {**{k: msg.get(k) for k in ("post_id", "channel_id", "root_id", "text")}, "ticket": key, "request": request},
    )


_WRITE = re.compile(
    r"(?i)\b(почини|исправь|поправь|закоммить|запушь|перезапусти|рестарт|опубликуй|напиши в (тикет|jira|mr)|"
    r"(добавь|оставь) комментари|внеси правк|правк[ау] в\b|в импорт)"
)


def _take_work(ctx, msg, task: str) -> dict:
    """Долгая работа: в очередь work (задача — от модели или текст сообщения при явном «в фоне») + «взял»
    в тред — без модели. Фоновый ход только читает: задача с записью — не в очередь (22.11 ревью сессий: «почини
    и перезапусти» ушло в фон, ход упёрся в права и вернул «не смог»)."""
    if _WRITE.search(task or ""):
        _send(
            ctx,
            msg,
            f"в фон не беру: «{_short(task)}» — это запись, а фоновый ход только читает. Правка кода в репе задачи — "
            "скажи «сделай ADAS-N» (задача) или попроси правку в MR; правку и перезапуск оркестратора, публикацию в "
            "Jira делаешь ты — могу подготовить diff или текст.",
        )
        core.mark(ctx, "chat", msg["post_id"])
        return {"post": msg["post_id"], "queued": None, "refused": "write"}
    wid = queue.enqueue(ctx, WORK_KIND, msg["post_id"], {**msg, "bg_task": task})
    if wid:
        _send(ctx, msg, f"взял: {_short(task)} — делаю в фоне, итог напишу сюда")
    core.mark(ctx, "chat", msg["post_id"])  # в очереди — сообщение обработано: poll его больше не берёт
    ctx.ledger.audit("chat.queued", msg["post_id"], "ok" if not ctx.dry_run else "dry", task[:60], run_id=ctx.run_id)
    return {"post": msg["post_id"], "queued": wid}


_KEY = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")


def _take_task(ctx, msg, todo: str, change: bool = False, said: str = "") -> dict:
    """Действие do <ключ>: проверка (тикет есть и назначен на меня) → в очередь work задание task.run → «взял».
    Без модели. Чужой / несуществующий тикет — ответ в тред, без очереди. said — текст ответа хода модели: назвал эту
    задачу («Взял в работу ADAS-N…») — своё «взял» не шлём (27.11 тред ADAS-55590 — два ответа подряд); отказ и «уже в
    работе» — всегда."""
    m = _KEY.search(todo.upper())
    key = m.group(1) if m else ""
    jira = ctx.services.jira
    rows = jira.search(f"key = {key} AND assignee = currentUser()", limit=1) if key and jira else []
    if not rows:
        text = (
            f"не беру: {key} не найдена или назначена не на тебя"
            if key
            else f"не беру: не понял, какую задачу ({_short(todo, 80)})"
        )
        _send(ctx, msg, text)
        core.mark(ctx, "chat", msg["post_id"])
        return {"post": msg["post_id"], "refused": key or todo}
    busy = [
        w
        for st in ("queued", "running")
        for w in ctx.ledger.work_items(st)
        if w["kind"] == TASK_KIND and w["key"].startswith(f"{key}#")
    ]
    payload = {**msg, "ticket": key, **({"change": True} if change else {})}
    wid = None if busy else queue.enqueue(ctx, TASK_KIND, f"{key}#{msg['post_id']}", payload)
    text = (
        f"{key} уже в работе — итог напишу в её тред"
        if busy
        else f"взял: {key} — {rows[0].get('summary', '')}. Делаю: анализ, правки, MR по репам; ссылки пришлю сюда"
    )
    if busy or (wid and not re.search(rf"(?<![\w-]){re.escape(key)}(?!\d)", said or "")):
        _send(ctx, msg, text)
    core.mark(ctx, "chat", msg["post_id"])
    ctx.ledger.audit("chat.task", msg["post_id"], "ok" if not ctx.dry_run else "dry", key, run_id=ctx.run_id)
    return {"post": msg["post_id"], "task": key, "queued": wid}


def _mr_link(ref: str) -> str:
    proj, _, iid = ref.partition("!")
    return f"[{ref.rsplit('/', 1)[-1]}]({identity.gitlab_url()}/{proj}/-/merge_requests/{iid})" if iid else ref


@queue.handler(DESCRIBE_KIND)
def run_describe(ctx, msg) -> dict:
    from orchestrator.agents.care.mr.precheck import describe

    text = describe(ctx, msg["mr"])
    _reply(ctx, msg, text)
    return {"post": msg["post_id"]}


@queue.handler(DIGEST_KIND)
def run_digest(ctx, msg) -> dict:
    """«@qwen digest»: тот же дайджест, что утром (сбор, статусы задач, текст), — ответом в тред, не в канал."""
    from orchestrator.agents.reports.digest import _collect, compose, narrate

    text, _ = compose(ctx, narrate(ctx, _collect(ctx)))
    _reply(ctx, msg, text)
    return {"post": msg["post_id"], "chars": len(text)}


def _request_with_thread(ctx, msg) -> str:
    """Просьба + мои уточнения в том же треде ПОСЛЕ неё (до старта/повтора хода): «тут предлагаю переводить
    tsr/tlr на контейнер…» без @qwen раньше не доходило до задачи (ADAS-52487)."""
    query = _query(ctx, msg)
    mm = getattr(ctx.services, "mattermost", None)
    root = root_of(msg)
    try:
        posts = mm.thread(root) if hasattr(mm, "thread") else []
    except Exception:  # noqa: BLE001
        return query
    from orchestrator.services.disclosure import is_ai

    me = getattr(mm.me(), "username", "") if hasattr(mm, "me") else ""
    t0 = next((p["at"] for p in posts if p["post_id"] == msg["post_id"]), 0)
    extra = [
        p["text"].strip()
        for p in posts
        if p["at"] > t0 and (not me or p.get("author") == me) and not is_ai(p["text"]) and "@qwen" not in p["text"]
    ]
    return query + (
        "\n\nУточнения владельца в треде (после просьбы):\n" + "\n".join(f"- {x}" for x in extra) if extra else ""
    )


def _done(r: dict) -> bool:
    return bool(r.get("mr")) or str(r.get("status") or "").startswith(("запушено", "dry"))


def _task_summary(key: str, details: list[dict], commented: bool = True) -> str:
    """Итог задачи в тред — коротко: MR по репам и сколько правок в каждом, что не сделано и почему (по репам).
    Список шагов (1.1…1.11) — в описании MR и комментарии тикета; в треде он дублировал (просьба 16.11).
    26.11 (ревью сессий): «не сделано: 9 — подробности в тикете», а в тикет ничего не ушло, и причины («нет
    чекаута», «нет verify») владелец искал в Jira — теперь причины здесь, ссылка — только если комментарий ушёл."""
    mrs, skipped, why = {}, 0, {}
    for r in details:
        if r.get("mr") and _done(r):
            mrs[r["mr"]] = mrs.get(r["mr"], 0) + 1
        elif r.get("repo") and not _done(r):
            skipped += 1
            why.setdefault(r["repo"].rsplit("/", 1)[-1], str(r.get("status") or "не сделан")[:140])
    head = (
        f"{key} — MR: " + ", ".join(f"{_mr_link(m)} ({n} {_plural(n)})" for m, n in mrs.items())
        if mrs
        else f"{key} — MR не открыты"
    )
    if not skipped:
        return head
    reasons = "; ".join(f"{repo} — {st}" for repo, st in why.items())
    link = f" (итог — в [тикете]({identity.jira_url().rstrip('/')}/browse/{key}))" if commented else ""
    return head + f"; не сделано: {skipped} — {reasons}{link}"


def _plural(n: int) -> str:
    return (
        "правка"
        if n % 10 == 1 and n % 100 != 11
        else "правки" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "правок"
    )


@queue.handler(TASK_KIND)
def run_task(ctx, msg) -> dict:
    """Задание task.run: пайплайн task по тикету (те же код и промпты, что `orc run task --ticket`), итог — в тред:
    коротко — MR по репам, сколько правок, что ждём."""
    from orchestrator.agents.task import task_one

    key = msg["ticket"]
    req = msg.get("request") or _request_with_thread(ctx, msg)
    out = task_one(ctx, {"id": key, "request": req, "change": bool(msg.get("change"))}) or {}
    details = out.get("details") or []
    if any(r.get("repo") for r in details):
        text = _task_summary(key, details, bool(out.get("commented")))
        if out.get("needs"):  # шаг отложен до зависимости (MR/тег) — одна строка
            text += f"\nждём: {_short(out['needs'], 200)}"
    else:
        # итог — сюда же, в тред, где просили: вывод и вопросы, чтобы доуточнить здесь и продолжить
        # (раньше — «итог в комментарии тикета», а вопросы сессии до треда не доходили; ADAS-52487)
        parts = [f"{key}: шагов с правками нет."]
        if out.get("deliverable") or out.get("verdict"):
            parts.append(f"Вывод: {(out.get('verdict') or out.get('deliverable'))[:1200]}")
        if out.get("needs"):
            parts.append(f"Нужно уточнить: {out['needs'][:1500]}")
        url = f"{identity.jira_url().rstrip('/')}/browse/{key}"
        if out.get("commented"):
            parts.append(
                f"Вывод и вопросы — в [комментарии тикета]({url}). Доуточни там комментарием — подхвачу и "
                f"продолжу; или здесь: `@qwen продолжи {key}: …`"
            )
        else:
            parts.append(f"Комментарий в тикет не ушёл. Доуточни здесь: `@qwen продолжи {key}: …`")
        text = "\n\n".join(parts)
    _reply(ctx, msg, text)
    return {"post": msg["post_id"], "ticket": key, "opened": out.get("opened", 0)}


@registry.agent("chat.handle_one")
def handle_one(ctx, msg):
    if msg.get("from_other"):  # меня упомянул другой — отвечаю, только если явно помогу (inbox/mention)
        from orchestrator.agents.inbox import act, mention, sessions

        try:
            ctxt = (
                prompts.block(prompts.render("chat.thread", posts="\n".join(msg["context"])))
                if msg.get("dm") and msg.get("context")
                else _thread_block(ctx, msg)
            )  # личка: её последние сообщения
            return mention.handle(ctx, msg, msg["text"].strip(), ctxt)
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
    query = _query(ctx, msg)
    if not query:
        raise SkipItem(f"{msg['post_id']}: пустой запрос")
    try:
        out = answer(ctx, msg, query)
    except SkipItem:
        raise
    except Exception as e:  # noqa: BLE001 — сообщение не теряем, но и не крутим ход модели каждую минуту
        _give_up_after(ctx, msg, query, e)
        raise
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
    text = ""
    if n >= limit:
        core.mark(ctx, "chat", msg["post_id"])
        text = f"не получилось ({n} попытки): {why}"
    elif n == 1:
        text = f"не получилось: {why} — попробую ещё раз"
    if text:  # отчёты джобы chat в канал не идут (notify.skip_jobs) — пишем в тот же тред
        _send(ctx, msg, text)


@queue.handler(WORK_KIND)
def run_queued(ctx, msg) -> dict:
    """Ход из очереди work: фоновая задача (chat.mm_background) в той же сессии треда, итог — в тред."""
    task = msg.get("bg_task") or _query(ctx, msg)
    text = _turn(ctx, msg, prompts.render("chat.mm_background", task=task))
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


_ASK_TICKET = re.compile(r"завед|завест|заводи|оформ|тикет|задач[уиа]\b|в\s+jira|в\s+жир", re.I)


def _ticket_asked(ctx, c) -> str:
    """Тикет — только по явной просьбе в сообщении. 20.11: «разбери и предложи решение» дважды кончилось задачами
    ADAS-55318/55322 на меня — модель сама дописала ticket в блок действий вопреки промпту."""
    if _ASK_TICKET.search(c.query or ""):
        return ""
    return "задачу не завожу — в сообщении не просили; нужна — напиши «заведи задачу»"


# --- возможности чата (agents/capabilities): порядок регистрации = порядок строк в промпте chat.mm -------------------------
def _register() -> None:
    """Возможности чата. Строки промпта — config/prompts/actions.md (секция = имя возможности, step_<имя> — для
    шагов «до закрытия»); здесь — только рамка, проверка и исполнители."""
    from orchestrator.agents import capabilities as caps
    from orchestrator.agents.inbox import ride_pin

    S, mm = caps.Capability, "mm"
    caps.register(
        S(
            "ticket",
            "new_ticket",
            {mm: lambda ctx, c: _make_ticket(ctx, c.msg, f"{c.query}\n\n(что оформить: {c.arg})")},
            check=_ticket_asked,
        )
    )
    caps.register(S("do", "task_my_ticket", {mm: _do}))
    caps.register(
        S(
            "fix",
            "fix_my_mr",
            {
                mm: lambda ctx, c: _take_fix(ctx, c.msg, c.arg, c.tgt),
                "gl": lambda ctx, c: _gitlab().fix_in_thread(ctx, c),
            },
            check=lambda ctx, c: _gitlab().check_fix(ctx, c),
        )
    )
    caps.register(
        S(
            "pin",
            "ride_pin",
            {mm: lambda ctx, c: _take_pin(ctx, c.msg, c.arg)},
            check=ride_pin.check_pin,
        )
    )
    caps.register(
        S(
            "ride_update",
            "ride_update",
            {mm: lambda ctx, c: _take_ride_update(ctx, c.msg, c.arg)},
            check=ride_pin.check_update,
        )
    )
    caps.register(S("aw_task", "new_ticket", {mm: lambda ctx, c: _aw().take_task(ctx, c.msg, c.arg, _send)}))
    caps.register(
        S(
            "aw_migrate",
            "task_my_ticket",
            {mm: lambda ctx, c: _aw().take_migrate(ctx, c.msg, c.arg, c.tgt, _send, queue_task, c.new)},
        )
    )
    caps.register(S("ride_check", "read", {mm: lambda ctx, c: _aw().take_ride_check(ctx, c.msg, c.arg, c.tgt, _send)}))
    caps.register(S("ride_merge", "ride_merge", {mm: lambda ctx, c: _take_ride_merge(ctx, c.msg, c.arg, c.tgt)}))
    caps.register(S("wait", "answer", {mm: lambda ctx, c: _take_wait(ctx, c.msg, c.arg, c.tgt, True, c.new)}))
    caps.register(S("unwait", "answer", {mm: lambda ctx, c: _take_wait(ctx, c.msg, c.arg, c.tgt, False, c.new)}))
    caps.register(S("pause", "mr_hold", {mm: lambda ctx, c: _take_hold(ctx, c.msg, c.arg, c.tgt, True)}))
    caps.register(S("resume", "mr_hold", {mm: lambda ctx, c: _take_hold(ctx, c.msg, c.arg, c.tgt, False)}))
    caps.register(S("background", "read", {mm: lambda ctx, c: _take_work(ctx, c.msg, c.arg)}))
    caps.register(S("answer", "answer"))  # ответ фактами (политика act: answer) — не действие блока


def _aw():
    from orchestrator.agents.inbox import aw

    return aw


def _gitlab():
    from orchestrator.agents.inbox import gitlab

    return gitlab


_register()
