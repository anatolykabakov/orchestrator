"""inbox/gitlab — адаптер GitLab (пайплайн gitlab_comments): ответить на ревью своего MR: триаж → фикс.

Два хода ОДНОЙ сессии задачи (ledger opencode.session.<тикет>), коротких промптов:
1. ТРИАЖ (orc-reader: read/grep/glob + git на чтение + MCP, без правок) — по каждому треду
   fix | answer | human | ignore; для fix — точная задача, для answer — ответ по существу.
2. ФИКС (orc-dev: то же + edit) — только задачи fix, минимально; неверное/небезопасное без
   решения по дизайну — пропустить. Отчёт: addressed / skipped.

Страховка — в оркестраторе: ветка MR вычекана до триажа; сборка — без зелёной нет
пуша; push с lease; «Поправил в <sha>: …» только по addressed и только при непустом диффе;
human — в GitLab молчим. Описание MR — коротким ходом той же сессии, PUT API.
dry (--dry-live): ходы и сборка идут, патч → traces, чекаут откатывается; ответы и описание —
в лог/traces, наружу ничего, сессия в ledger не пишется.
Дедуп: fc_seen (вердикт на этом состоянии треда — last_note_id), fc_handled (журнал).

Реплики «@qwen …» в тредах MR — inbox/gitlab_chat.
"""

from __future__ import annotations

import collections
import json
import os
import re
import time
from dataclasses import dataclass, field

from orchestrator.core import Filter, ForEach, Limit, registry
from orchestrator.core.errors import SkipItem
from orchestrator.services.vcs.repo import repo_lock
from orchestrator.services.vcs.repo import discard
from orchestrator.agents import prompts, work
from orchestrator.agents.taskctx import (
    DEV,
    handoff_note,
    READER,
    delta_note,
    lockdir,
    parent_ticket,
    repo_dir,
    repo_dir_for,
    resumed,
    save_session,
    session_key,
    task_session,
    tracedir,
    workspace,
)
from orchestrator.agents.inbox import core, status
from orchestrator.agents.inbox import hold as holds
from orchestrator.agents.inbox import split as splitter

FIX = "fix"


SPLIT = splitter.SPLIT  # вынести часть MR в отдельный MR (просьба ревьюера «резать»)


ELSEWHERE = "elsewhere"  # замечание в этом MR, правки — в других моих MR (кросс-репо, navigation!418 → lmb!182)
# словарь триажа общий со всеми входами (inbox/act.VERDICTS): «fixes» — правки в других моих MR; «elsewhere» —
# прежнее слово (кэш вердиктов fc.verdict.* за сутки)
_ALIASES = {"fixes": ELSEWHERE}


ANSWER, HUMAN, IGNORE = core.ANSWER, core.HUMAN, core.IGNORE


def _origin(mr, tid):
    return f"{mr['id']}#{tid}"


def _seen_key(mr, t):
    return f"{mr['id']}#{t['id']}#{t.get('last_note_id', '')}"


def _actionable(ctx, mr):
    """Треды, ждущие меня: открыт, последний коммент не мой, вердикт на этом состоянии не вынесен."""
    gl = ctx.services.gitlab
    me = gl.me()
    out = []
    trig = str(ctx.settings.get("chat.trigger", "@qwen")).lower()
    for t in gl.unresolved_threads(mr["id"]):
        decision = _owner_decision(ctx, mr, t, me)
        cmd = _open_command(t, me, trig)
        if cmd and core.seen(ctx, "fc_seen", f"{_origin(mr, t['id'])}#{cmd}"):
            cmd = ""
        answered = _answered(t, me) and not decision and not cmd
        moved = _head_moved(ctx, mr, t)
        if answered or (core.seen(ctx, "fc_seen", _seen_key(mr, t)) and not moved) or _qwen_command(ctx, t, me):
            continue
        if moved:
            t["head_moved"] = True
        if decision:
            t["owner_decision"] = True
        if cmd:
            t["command_id"] = cmd
        if _acknowledgement(t, me):
            # 23.11 (ревью сессий appware!377, ход 5): тред, где последнее — короткое «ок/спасибо/согласен» без
            # вопроса, давал ход модели на 6,8 тыс. знаков с итогом ignore; такое — мимо модели
            ctx.log.info(f"{mr['id']}: тред {t['id'][:8]} — одобрение без вопроса, пропускаю")
            core.mark(ctx, "fc_seen", _seen_key(mr, t))
            continue
        out.append(t)
    return out


def _open_command(t, me, trig: str) -> str:
    """id моей команды боту без триггера чата («Убери так же в tlr»), на которую правки по ревью ещё не ответили
    ('' — нет). 07.12 tsr!82: команда ждала, пока сессия задачи занята, а затем итог прошлого задания (роль chat)
    встал последним в тред — тред сочли отвеченным, просьба пропала."""
    from orchestrator.services.disclosure import is_ai, role_of

    for r in reversed(t.get("replies") or []):
        text = r.get("text") or ""
        if role_of(text) == "fix_comments":
            return ""
        if r.get("author") == me and not is_ai(text) and trig not in text.lower() and _to_bot(text):
            return str(r.get("id") or "")
    return ""


def _handed_key(mr, t) -> str:
    return f"fc.human.{_origin(mr, t['id'])}"


def _head_key(mr, t) -> str:
    return f"fc.human_head.{_origin(mr, t['id'])}"


def _head_moved(ctx, mr, t) -> bool:
    """Тред отдан мне (human), а в MR с тех пор новый коммит: правка могла закрыть вопрос — снова триаж.
    08.12 tlr!61: Шубин «Зачем опция?» → human; опцию убрали заданием из tsr!82, тред остался без ответа."""
    at = ctx.ledger.get_state(_head_key(mr, t), "") or ""
    return bool(at and mr.get("sha") and at != mr["sha"] and ctx.ledger.get_state(_handed_key(mr, t), ""))


def _owner_decision(ctx, mr, t, me) -> bool:
    """Тред отдавали мне (вердикт human), и после этого последняя реплика — моя, без @qwen: это моё решение по
    треду — снова в триаж. Обычный мой ответ ревьюеру в неотданном треде — по-прежнему «отвечен» (_answered).
    07.12 tsr!82: Шубин «убрать сырой режим» → human (против тикета); мой ответ «согласен» до демона не доходил."""
    at = ctx.ledger.get_state(_handed_key(mr, t), "") or ""
    voice = t.get("last_voice") or ""
    mine = t.get("last_author") == me and not voice.startswith("ai:")
    return bool(at) and mine and str(t.get("last_note_id", "")) != at


_ACK = re.compile(
    r"(?i)^\W*(ок|ok|okay|lgtm|👍|✅|спасибо|thanks|thank you|thx|согласен|agreed|принято|понял|понятно|хорошо|"
    r"отлично|норм|супер|great|good|done|approve[d]?|апрув|resolved|решено)\b"
)


def _acknowledgement(t, me) -> bool:
    """Последняя реплика — чужое короткое одобрение без вопроса и просьбы."""
    notes = t.get("notes") or []
    last = notes[-1] if notes else {}
    body = str(last.get("body") or "").strip()
    if not body or last.get("author") == me or "?" in body or len(body) > 120:
        return False
    return bool(_ACK.match(body)) and not re.search(
        r"(?i)\b(но|but|however|только|please|пожалуйста|надо|нужно)\b", body
    )


def _qwen_command(ctx, t, me) -> bool:
    """Последняя реплика — моя команда агенту (@qwen) — её ведёт gitlab_chat, а не правки по ревью."""
    trig = str(ctx.settings.get("chat.trigger", "@qwen")).lower()
    # тред gitlab_comments (mr_model): первая реплика — author/text, дальше replies[{author, text}]; поля notes
    # там нет — 25.11 lmb!150: проверка читала notes, всегда видела пустой тред, и @qwen отвечали обе джобы
    replies = t.get("replies") or []
    if replies:
        author, body = replies[-1].get("author"), replies[-1].get("text")
    elif "text" in t:
        author, body = t.get("author"), t.get("text")
    else:
        notes = t.get("notes") or []
        last = notes[-1] if notes else {}
        author, body = last.get("author"), last.get("body")
    return author == me and trig in str(body or "").lower()


_COMMAND = re.compile(
    r"(?<![\w-])@?qwen\b|\?\s*$|^\s*(сделай|поправь|исправь|добавь|убери|удали|проверь|ответь|посмотри|перенеси|"
    r"переделай|верни|обнови|допиши|глянь|разберись)",
    re.I | re.M,
)


def _to_bot(text: str) -> bool:
    """Реплика владельца — команда/вопрос боту (а не ответ ревьюеру)."""
    return bool(_COMMAND.search(text or ""))


def _answered(t, me) -> bool:
    """Последнее слово в треде — за ассистентом? Реплики пользователя без подписи ИИ и ассистента ревью — ждут
    ответа, как реплики людей."""
    v = t.get("last_voice")
    if v is None:
        return t.get("last_author") == me
    if (
        t.get("last_author") == me
        and t.get("author") not in (me, None)
        and not v.startswith("ai:")
        and not _to_bot((t.get("replies") or [{}])[-1].get("text") or "")
    ):
        # 26.11 (ревью сессий appware!375): я сам ответил ревьюеру («Поправил в …») — бот писал в 5 тредов эхо
        # «Проверил: да, так и есть». Моя реплика в чужом треде без обращения к боту — ответ, не команда
        return True
    # последним ответил ассистент (правки по ревью, @qwen в треде, исполнитель правки) — тред отвечен; ассистент
    # ревью в моём MR не пишет. Иначе после ответа @qwen правки по ревью отвечали в тот же тред ещё раз (claude-plugins!8)
    return v.startswith("ai:") and v != "ai:review"


def _reply(gl, mr, tid, text):
    return gl.reply_thread(mr["id"], tid, text, role="fix_comments")  # подпись и тег роли — mark()


def _mark(ctx, mr, t):
    core.mark(ctx, "fc_seen", _seen_key(mr, t))  # dry не мутирует дедуп (иначе засорит actionable)
    if t.get("command_id"):
        core.mark(ctx, "fc_seen", f"{_origin(mr, t['id'])}#{t['command_id']}")
    core.mark(ctx, "fc_handled", _origin(mr, t["id"]))


def _clean(text: str) -> str:
    return re.sub(r"\s*<!--.*?-->", "", text or "", flags=re.S).strip()  # служебные маркеры ботов


def _say(author: str, text: str) -> str:
    """«автор: реплика» без подписи ассистента «🤖 … AI-generated» (аудит сессий 21.11: подпись в каждой реплике);
    реплика ассистента — «ассистент»."""
    from orchestrator.services.disclosure import is_ai, plain

    return f"{'ассистент' if is_ai(text or '') else author}: {plain(_clean(text))}"


SNIPPET_LINES, SNIPPETS_CAP = 12, 12000


def _snippet(root: str, path: str, line: int) -> str:
    """Код вокруг строки треда из клона ветки MR (±SNIPPET_LINES) — модель шла за ним первыми вызовами: примерно
    половина триажей и 7 из 10 правок по ревью (аудит сессий 21.11)."""
    try:
        with open(os.path.join(root, path), encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return ""
    a, b = max(1, line - SNIPPET_LINES), min(len(lines), line + SNIPPET_LINES)
    return "\n".join(f"      {i}{'>' if i == line else ':'} {lines[i - 1][:200]}" for i in range(a, b + 1))


def render_threads(threads, root: str = "") -> str:
    out, budget = [], SNIPPETS_CAP
    for n, t in enumerate(threads, 1):
        where = f"{t['path']}:{t.get('line', 0)}" if t.get("path") else "общий"
        out.append(f"#{n} [{where}] {_say(t.get('author', 'ревьюер'), t['text'])}")
        out += [f"   ↳ {_say(r['author'], r['text'])}" for r in t.get("replies", [])]
        if t.get("owner_decision"):
            out.append(
                "   ⚑ тред отдавался владельцу MR, последняя реплика — его решение: выполни его (fix, правки в других"
                " MR — в elsewhere; answer), human — только если решение неясно"
            )
        if root and t.get("path") and t.get("line") and budget > 0:
            code = _snippet(root, t["path"], int(t["line"]))
            if code:
                out.append(f"   код в ветке MR сейчас ({t['path']}):\n{code}"[:budget])
                budget -= len(code)
    return "\n".join(out)


def _drop_desc_mentions(reply: str) -> str:
    """Фразы модели про описание MR («Описание привожу в соответствие») — вон: о правке описания
    пишет оркестратор, и только если она прошла."""
    parts = re.split(r"(?<=[.!?])\s+", reply.strip())
    return " ".join(x for x in parts if not re.search(r"описани[еяю]", x, re.I)).strip()


_SUB = re.compile(r"(?:сабмодул|подмодул|submodule|gitlink)\w*\s+`?([\w./-]+)", re.I)


_SUB_MOVE = re.compile(r"перевест|поднят|подним|сдвин|вернут|обнов|переключ|bump|move", re.I)


_CODE_FILE = re.compile(r"\.(?:cpp|cc|hpp|hh|h|c|py|cmake|txt|json|ya?ml|cfg|proto|md|sh)\b")


def _git_op(task: str) -> str:
    """Fix-задача — только перевод указателя сабмодуля → текст «к тебе» с командой; иначе пусто.

    26.11 (ревью сессий 25.11, ADAS-55323 ход 6): «Перевести сабмодуль depend/atom_addon на 899b0252» ушло в ход
    правки — модель ответила «gitlink правится только git'ом», ход впустую. Ссылки на подмодули демон в коммит
    не кладёт намеренно (repo.stage_all, adcu!2841) — такую правку делает человек."""
    sub, shas = _SUB.search(task), re.findall(r"\b[0-9a-f]{7,40}\b", task)
    if not (sub and shas and _SUB_MOVE.search(task)):
        return ""
    if _CODE_FILE.search(re.sub(r"\([^)]*\)", "", task)):  # есть правка файлов кода — не чистая git-операция
        return ""
    path, sha = sub.group(1).rstrip(".,:;`"), shas[-1]
    return f"git: сабмодуль {path} → {sha[:9]} (fetch+checkout в нём, add, commit — правкой кода не сделать)"


def _norm(item: dict) -> dict:
    """Пункт триажа → {verdict, task, deferred, reply, desc[, paths, title]}. Мусор/без текста → human."""
    v = str(item.get("verdict", "")).lower()
    v = _ALIASES.get(v.strip(), v)
    verdict = next((x for x in (holds.HOLD, SPLIT, ELSEWHERE, FIX, ANSWER, HUMAN, IGNORE) if x in v), HUMAN)
    out = {k: str(item.get(k, "") or "").strip() for k in ("task", "deferred", "reply", "desc")}
    if verdict == SPLIT:
        paths = item.get("paths") or []
        paths = re.split(r"[,\s]+", paths) if isinstance(paths, str) else [str(x) for x in paths]
        out["paths"] = [x.strip() for x in paths if x and x.strip()]
        out["title"] = str(item.get("title", "") or "").strip()
        out["body"] = str(item.get("body", "") or "").strip()
        if not out["paths"]:
            verdict = HUMAN
    if verdict in (ELSEWHERE, FIX):  # у fix — правки в соседних MR вдобавок к этой
        out["elsewhere"] = [
            {"mr": str(f.get("mr") or "").strip(), "task": str(f.get("task") or "").strip()}
            for f in (item.get("fixes") or item.get("elsewhere") or [])
            if isinstance(f, dict) and str(f.get("task") or "").strip()
        ]
    if verdict == ELSEWHERE:
        out["human"] = str(item.get("human", "") or "").strip()
        if not out["elsewhere"]:
            verdict = HUMAN
            out["task"] = out["task"] or out["human"]
    if re.match(r"(ничего|нет|не требуется|—|-|n/?a)(\W|$)", out["deferred"], re.I):
        out["deferred"] = ""  # «Ничего — правка закрывает…» — не остаток
    if (verdict == FIX and not out["task"]) or (verdict == ANSWER and not out["reply"]):
        verdict = HUMAN
    if verdict == FIX and _git_op(out["task"]):
        verdict, out["why"] = HUMAN, _git_op(out["task"])
    if verdict == HUMAN and not out.get("why"):
        # пояснение модели — в «❗ к тебе» и лог (07.12: tsr!82 — причина в поле human терялась, пришло «решать тебе»)
        out["why"] = str(item.get("human", "") or "").strip()
    return {"verdict": verdict, **out}


def _policy(ctx, mr, t, v: dict) -> dict:
    """Вердикт триажа треда → общая политика (inbox/act: мой MR, рамки автономии core/autonomy). Чья просьба —
    по последней реплике треда (я / другие). Таблица по умолчанию вердикты не меняет (правка в моём MR и ответ —
    сами); «ask» в рамках — тред уходит ко мне с причиной, «off» — пропуск. Ревьюер-ассистент — тоже я."""
    from orchestrator.agents.inbox import act

    if v["verdict"] not in (FIX, ANSWER, SPLIT):
        return v
    as_fix = FIX if v["verdict"] == SPLIT else v["verdict"]  # разделение — правка моего MR, рамки те же
    task = v["task"] or v.get("title") or "разделить MR"
    d = act.normalize({"verdict": as_fix, "reply": v["reply"], "task": task})
    # замечание нашего ревьюера (ai:review) к моему MR — моя просьба: ревью запускаю я (19.11: треды mr-review в
    # adcu!2930 уходили ко мне «по рамкам автономии», как чужие)
    d = act.policy(ctx, d, owner=t.get("last_voice") in ("me", "ai:review"), mr=mr, ticket="")
    verdict = {"fix": FIX, "answer": ANSWER, "ignore": IGNORE}.get(d["verdict"], HUMAN)
    if verdict == FIX and v["verdict"] == SPLIT:
        verdict = SPLIT
    return {**v, "verdict": verdict, "why": d.get("why", "") if verdict == HUMAN else ""}


def _turn(ctx, prompt, *, sid, agent, tag, eng):
    data, sid = work.turn(ctx, eng, prompt, sid, agent, tag, finish_now=True)
    return (data if data is not None else {}), sid


VERDICT_TTL = 24 * 3600  # решение триажа по треду живёт сутки (тред не менялся)


def _verdict_key(mr, t) -> str:
    return f"fc.verdict.{_seen_key(mr, t)}"  # тред + его последняя реплика: новая реплика — новый триаж


def _cached_verdicts(ctx, mr, threads):
    """Решения прошлого триажа по всем тредам (если тредов не трогали и не протухло) или None."""
    if any(t.get("head_moved") for t in threads):  # новый коммит после «human» — вердикт пересматриваем
        return None
    out = []
    for t in threads:
        try:
            d = json.loads(ctx.ledger.get_state(_verdict_key(mr, t), "") or "")
        except (ValueError, TypeError):
            return None
        if not isinstance(d, dict) or time.time() - d.get("at", 0) > VERDICT_TTL:
            return None
        out.append(d["v"])
    return out


def _store_verdicts(ctx, mr, threads, verdicts) -> None:
    if ctx.dry_run:
        return
    for t, v in zip(threads, verdicts):
        ctx.ledger.set_state(_verdict_key(mr, t), json.dumps({"at": time.time(), "v": v}, ensure_ascii=False))


DESC_CAP = 4000


_DESC_PENDING: dict[str, tuple[str, str]] = {}


def _desc_sent(ctx, sid_before: str, sid_after: str) -> None:
    got = _DESC_PENDING.pop(sid_before, None)
    if got and sid_after and not ctx.dry_run:
        ctx.ledger.set_state(f"fc.desc_sent.{sid_after}", got[0])
        ctx.ledger.set_state(f"fc.desc_text.{sid_after}", got[1])


def _desc_for_triage(ctx, mr, sid: str) -> str:
    """Описание MR в триаж: уже отправленное в эту сессию и не изменившееся — строкой «не менялось»; длинное —
    с обрезкой (аудит сессий 21.11: 23 тыс. знаков описания на тред в 338 знаков, 59% промпта — повтор)."""
    import hashlib

    from orchestrator.services.disclosure import plain

    import difflib

    text = plain(_clean(mr.get("description", ""))) or "(пусто)"
    h = hashlib.sha1(text.encode()).hexdigest()[:12]
    key = f"fc.desc_sent.{sid}"
    if sid and ctx.ledger.get_state(key, "") == h:
        return "(описание MR не менялось с прошлого хода этой сессии — оно выше)"
    prev = ctx.ledger.get_state(f"fc.desc_text.{sid}", "") if sid else ""
    # «описание уже в сессии» — отмечаем ПОСЛЕ хода (_desc_sent): ход не дошёл до сервера — описания в сессии нет
    # (ревью 26.11: следующий триаж получал «оно выше», а выше ничего не было)
    _DESC_PENDING[sid] = (h, text)
    if prev:
        # 26.11 (ревью сессий 25.11, 52774): описание правит сам бот после фиксов — хеш другой, и в ходы 4, 8, 10
        # уходил весь текст (~4,8 тыс. с шапкой) ради пары строк. Прошлая версия уже в сессии — только изменения
        diff = [
            ln
            for ln in difflib.unified_diff(prev.splitlines(), text.splitlines(), lineterm="", n=0)
            if not ln.startswith(("---", "+++", "@@"))
        ]
        body = "\n".join(diff)
        if body and len(body) < len(text) // 2:
            return (
                f"(описание MR изменилось с прошлого хода этой сессии — изменения, «-» убрано, «+» добавлено):\n{body}"
            )
    return (
        text
        if len(text) <= DESC_CAP
        else text[:DESC_CAP] + f"\n… (описание обрезано: {len(text)} знаков; целиком — mr_info)"
    )


def triage_turn(ctx, mr, threads, repo, sid, eng=None):
    """Ход 1: вердикт по каждому треду → ([norm по порядку тредов], sid)."""
    eng = eng or ctx.services.engine
    ticket = parent_ticket(mr)
    # карта кода проекта — быстрее ориентироваться
    runbook, sent = prompts.runbooks_once(ctx, sid, [ctx.services.runbooks.item(mr["project"])])
    rules, sent2 = prompts.rules(ctx, sid, "gitlab_comments.triage_rules", "Правила триажа тредов")
    decisions, sent3 = prompts.decisions_once(
        ctx, sid, mr.get("resolved_log") or [], [t.get("path", "") for t in threads]
    )
    prompt = prompts.render(
        "gitlab_comments.triage",
        context=delta_note(ctx, session_key(mr), mr) if sid else handoff_note(ctx, session_key(mr)),
        runbook=runbook,
        rules=rules,
        decisions=decisions,
        mr=mr["id"],
        ticket=f" (задача {ticket})" if ticket else "",
        branch=mr.get("branch", ""),
        repo=repo,
        resume=" " + prompts.text("session.tools_resume") if resumed(eng, sid) else "",
        title=mr.get("title", ""),
        description=_desc_for_triage(ctx, mr, sid),
        threads=render_threads(threads, os.path.join(workspace(ctx), repo) if repo else ""),
    )
    # одна роль на сессию: триаж и правка в одной сессии под orc-dev — opencode при смене агента заново вставляет
    # каталог инструментов (12–16% истории) и первый MCP-вызов падает «Unknown tool» (аудит сессий 21.11).
    # Триаж только читает: промпт «ничего не правь», грязный клон откатывается, ручные чекауты сторожит guard
    agent = DEV if ctx.settings.get("gitlab_comments.one_role", True) else READER
    sid0 = sid
    data, sid = _turn(ctx, prompt, sid=sid, agent=agent, tag="triage", eng=eng)
    if data:
        _desc_sent(ctx, sid0, sid)
    else:
        _DESC_PENDING.pop(sid0, None)
    if data and not isinstance(data.get("items"), list) and sid and not ctx.dry_run:  # пустой — уже просили в _turn
        # ответ есть, но без items (битый JSON → взят вложенный пункт): без этого все треды молча уходили человеку
        ctx.log.info(f"триаж {mr['id']}: в ответе нет items")
        again, sid = work.finish(ctx, eng or ctx.services.engine, sid, agent, "triage")
        data = again if isinstance(again, dict) and isinstance(again.get("items"), list) else data
        if not isinstance(data.get("items"), list):
            ctx.log.info(f"триаж {mr['id']}: разборного итога нет — треды человеку")
    prompts.mark_sent(ctx, sid, sent + sent2 + sent3)
    by_n = core.by_n(data, _norm)
    empty = {"verdict": HUMAN, "task": "", "deferred": "", "reply": "", "desc": ""}
    return [by_n.get(n, empty) for n in range(1, len(threads) + 1)], sid


def fix_turn(ctx, mr, threads, verdicts, repo, sid, eng=None):
    eng = eng or ctx.services.engine
    """Ход 2 (та же сессия): правки по fix → ({n: summary} addressed, {n: reason} skipped, sid)."""
    tasks = "\n".join(
        f"#{n} [{t['path']}:{t.get('line', 0)}] {v['task']}" if t.get("path") else f"#{n} {v['task']}"
        for n, (t, v) in enumerate(zip(threads, verdicts), 1)
        if v["verdict"] == FIX
    )
    rules, sent = prompts.rules(ctx, sid, "gitlab_comments.fix_rules", "Правила правки по ревью")
    data, sid = _turn(
        ctx,
        prompts.render("gitlab_comments.fix", repo=repo, tasks=tasks, rules=rules),
        sid=sid,
        agent=DEV,
        tag="fix",
        eng=eng,
    )
    prompts.mark_sent(ctx, sid, sent)
    if not isinstance(data, dict) or not ("addressed" in data or "skipped" in data):
        return None, {}, sid  # ход кодера сорвался (таймаут, останов демона) — не «решать человеку»

    done, skipped = work.parse_report(data)
    return {n: d["summary"] for n, d in done.items()}, skipped, sid


def _update_description(ctx, mr, notes: list[str], sid: str, done: list[str] = (), eng=None) -> bool:
    """Ход той же сессии (orc-reader) → исправленное описание → PUT через API. True — обновлено.
    notes — что поправить по замечаниям; done — что правка этого хода изменила в коде."""
    gl = ctx.services.gitlab
    body = (mr.get("description") or "").strip()
    if not (notes or done) or not body:
        return False
    lst = lambda xs: "\n".join(f"- {x}" for x in xs) or "- (нет)"  # noqa: E731
    # чистая сессия: всё нужное (замечания, что сделано, тело) — в промпте; история задачи ему не нужна
    # (аудит сессий 21.11: описание MR стартовало со 146 тыс. токенов истории при 0 вызовов инструментов)
    final, _ = (eng or ctx.services.engine).run(
        prompts.render("gitlab_comments.description", mr=mr["id"], notes=lst(notes), done=lst(done), body=body),
        cwd=workspace(ctx),
        resume="",
        agent=READER,
        timeout=int(ctx.settings.get("gitlab_comments.desc_timeout_s", 300)),  # 26.11: до 44 вызовов и 5 мин
        stream_path=os.path.join(tracedir(ctx), f"oc-desc-{ctx.run_id}.jsonl"),
    )
    m = re.search(r"===\s*description\s*===\s*(.+?)\s*===\s*end\s*===", final or "", re.S)
    text = m.group(1).strip() if m else ""
    if len(text) < max(80, len(body) // 3):  # пусто/обрезано — не портим описание
        ctx.log.info(f"{mr['id']}: исправленное описание не получено — не трогаю")
        return False
    if ctx.dry_run:
        dest = os.path.join(tracedir(ctx), f"oc-desc-{ctx.run_id}.md")
        with open(dest, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        ctx.log.info(f"[dry] новое описание MR {mr['id']} → {dest}")
    return (
        ctx.effect(
            "update MR description",
            mr["id"],
            lambda: gl.set_description(mr["id"], text) or True,
            audit="gitlab_comments.description",
            detail="; ".join([*notes, *done])[:80],
        )
        is not None
    )


def select_my_mrs(ctx, _p):
    """Полный обход моих MR раз в 2 ч; между ними — только MR с новыми репликами (watch: mr.note / mr.new)."""
    from orchestrator.agents.care.events import wake

    gl = ctx.services.gitlab
    if gl.targets:  # явный --mr
        return gl.open_mrs()
    g = wake.gate(ctx, "gitlab-comments")
    if g is None:
        return []
    full, keys = g
    projects = ctx.settings.get("review.projects", [])
    if full:
        return gl.open_mrs(projects or None)
    return _by_id(ctx, gl, keys)


def _wake_again(ctx, mr) -> None:
    """Работа по MR осталась на следующий прогон — разбудить gitlab-comments по нему (agents/care/wake)."""
    from orchestrator.agents.care.events import wake

    wake.poke(ctx, "gitlab-comments", mr.get("id", ""))


def _by_id(ctx, gl, keys) -> list[dict]:
    """MR по id (детали и треды) — только те, по которым было событие."""
    out = []
    for k in sorted(keys):
        try:
            out.append(gl.get_mr(k))
        except Exception as e:  # noqa: BLE001 — один MR не роняет остальные
            ctx.log.info(f"{k}: MR не прочитан ({type(e).__name__})")
    return out


def _who(t, mr=None, note_id="") -> str:
    """«автор (path:line)»; с MR и id ноты — ссылкой на ноту (Mattermost: [текст](url#note_id))."""
    where = f" ({t['path']}:{t.get('line') or 0})" if t.get("path") else ""
    text = f"{t.get('last_author') or t.get('author') or '?'}{where}"
    nid = note_id or t.get("last_note_id", "")
    url = (mr or {}).get("web_url", "")
    return f"[{text}]({url}#note_{nid})" if url and nid else text


def _thread_link(mr, t) -> str:
    """«[тред](url#note_…)» — ссылка на последнюю реплику треда; без web_url — «тред»."""
    nid, url = t.get("last_note_id", ""), (mr or {}).get("web_url", "")
    return f"[тред]({url}#note_{nid})" if url and nid else "тред"


def _short(text: str, n: int = 160) -> str:
    one = " ".join((text or "").split())
    return one[:n] + ("…" if len(one) > n else "")


def _pending_key(mr) -> str:
    return f"fc.pending.{mr['id']}"


def _flush_pending(ctx, mr, threads) -> list[dict]:
    """Ответы «Поправил в <sha>» по правке, которая запушена, но ход оборвался до ответов (13.11, !248:
    перезапуск через 4 с после push — тред остался без ответа, следующий прогон нашёл правку уже в ветке,
    «файлы не изменены» → к человеку). Публикует их и возвращает треды без отвеченных."""
    try:
        pend = ctx.ledger.get_json(_pending_key(mr), {})
    except ValueError:
        pend = {}
    if not pend.get("items") or ctx.dry_run:
        return threads
    gl, rest = ctx.services.gitlab, []
    seen_at = pend.get("last") or {}  # last_note_id треда на момент push
    for t in threads:
        text = pend["items"].get(t["id"])
        if not text or (t["id"] in seen_at and str(t.get("last_note_id", "")) != seen_at[t["id"]]):
            # после обрыва ревьюер дописал в тред — это новая просьба: в обычный триаж, не «Поправил» вслепую
            rest.append(t)
            continue
        ctx.effect(
            "reply thread",
            _origin(mr, t["id"]),
            lambda t=t, text=text: _reply(gl, mr, t["id"], text),
            audit="gitlab_comments.fix",
            audit_target=mr["id"],
            detail=f"(после обрыва) {text[:70]}",
        )
        ctx.log.info(f"{_origin(mr, t['id'])}: ответ по правке {pend.get('sha', '')[:8]} — после обрыва хода")
        _mark(ctx, mr, t)
    ctx.ledger.set_state(_pending_key(mr), "")
    return rest


def gitlab_comments_one(ctx, mr):
    """Треды MR, ждущие меня → триаж → правка → описание → ответы. Вся цепочка — под локом сессии задачи:
    между её ходами в ту же сессию не вклинится ход другой джобы (архитектура c)."""
    from orchestrator.core.slots import session_busy, session_chain

    if session_busy(session_key(mr), lockdir(ctx)):
        # 27.11 (ревью): сессия задачи занята task.run (часами) — не висеть на локе, держа слот; следующим прогоном
        _wake_again(ctx, mr)
        raise SkipItem(f"{mr['id']}: сессия задачи занята — разберу после неё")
    with session_chain(session_key(mr), lockdir(ctx)):
        return _gitlab_comments_one(ctx, mr)


@dataclass
class _Landed:
    """Итог правки MR за ход — общий вход описания, ответов по тредам и отчёта (n — номер треда с 1)."""

    sha: str = ""
    landed: bool = False  # правка реально в ветке (dry — зелёная)
    addressed: dict = field(default_factory=dict)  # n → что поправлено
    skipped: dict = field(default_factory=dict)  # n → почему кодер пропустил
    postponed: set = field(default_factory=set)  # n сверх лимита правок за ход
    splits: dict = field(default_factory=dict)  # n → итог разделения MR
    coder_failed: bool = False
    files: list = field(default_factory=list)  # файлы коммита правки (live)
    env_failed: str = ""  # сборка упала на среде (conan-профиль, сеть, диск) — правка не виновата, повтор позже
    desc_done: bool = False


def _gitlab_comments_one(ctx, mr):
    git = ctx.services.git
    h = holds.active(ctx, mr)
    if h:
        raise SkipItem(f"{mr['id']}: на паузе по просьбе {h.get('who', '?')} — {h.get('why', '')[:80]}")
    threads = _flush_pending(ctx, mr, _actionable(ctx, mr))
    if not threads:
        raise SkipItem(f"{mr['id']}: нет тредов, ждущих меня")
    key, _ = core.session_for(parent_ticket(mr), mr, session_key(mr))
    eng = ctx.services.engine
    addressed, skipped = {}, {}
    coder_failed = False
    with repo_lock(lockdir(ctx), mr["project"]):
        # ветка MR — в постоянном чекауте внутри workspace ДО триажа: модель читает код там
        wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
        repo = repo_dir(ctx, wt.path) if wt else repo_dir_for(ctx, mr["project"])
        sid0 = task_session(ctx, key, eng)
        cached = _cached_verdicts(ctx, mr, threads) if sid0 else None
        if cached:  # прошлая попытка сорвалась не на модели (push/прокси/сборка), треды не менялись
            verdicts, sid = cached, sid0
            ctx.log.info(f"{mr['id']}: триаж из прошлой попытки (новых реплик нет) — сразу к правке")
        else:
            from orchestrator.agents.taskctx import protected_check, protected_snapshot

            guard = protected_snapshot(ctx)
            verdicts, sid = triage_turn(ctx, mr, threads, repo, sid0, eng)
            protected_check(ctx, guard, f"триаж {mr['id']}", allow=wt.path if wt else "")
            _store_verdicts(ctx, mr, threads, verdicts)
        verdicts = [_policy(ctx, mr, t, v) for t, v in zip(threads, verdicts)]  # рамки автономии (inbox/act)
        if wt and git.dirty(wt.path):  # триаж только читает: что-то изменил — не в коммит
            ctx.log.info(f"{mr['id']}: после триажа чекаут грязный — откатываю")
            discard(wt.path, "HEAD")
        hold_n = next((n for n, v in enumerate(verdicts, 1) if v["verdict"] == holds.HOLD), 0)
        if hold_n:  # «пока ничего не правьте» — пауза на весь MR, этим ходом ничего не трогаем
            return _hold(ctx, mr, threads[hold_n - 1], verdicts[hold_n - 1])
        for t, v in zip(threads, verdicts):
            ctx.log.info(f"триаж {_origin(mr, t['id'])}: {v['verdict']} {(v['task'] or v.get('why', ''))[:100]}")
        if wt and any(v["verdict"] == FIX for v in verdicts):
            from orchestrator.services.vcs.repo import build_configured

            if not build_configured(ctx.settings, mr["project"], wt.path):
                # 26.11 (ревью сессий bag-player-cpp!130): без verify правка всё равно откатывается при посадке —
                # 4 хода кодера (~1 ч, 18 правок) в мусор, и «правка не легла» без причины. Сразу человеку, с причиной
                why = f"нет verify для {mr['project']} (config/verify) — правку не делал: без проверки сборки не пушу"
                ctx.log.info(f"{mr['id']}: {why}")
                verdicts = [dict(v, verdict=HUMAN, why=why) if v["verdict"] == FIX else v for v in verdicts]
        # не больше max_fixes_per_mr правок за ход кодера (как autofix orchestra): длинный список задач
        # qwen делает хуже, а лишние треды не теряются — следующий прогон возьмёт их (без ответа и дедупа)
        fix_ns = [n for n, v in enumerate(verdicts, 1) if v["verdict"] == FIX]
        postponed = set(fix_ns[core.limit(ctx, "gitlab_comments", "max_fixes_per_mr", 5) :])
        if postponed:
            _wake_again(ctx, mr)  # остаток правок — следующим прогоном, не ждать полного обхода
            ctx.log.info(
                f"{mr['id']}: правок {len(fix_ns)} — беру {len(fix_ns) - len(postponed)}, "
                f"остальные {len(postponed)} в следующий прогон"
            )
        to_fix = [dict(v, verdict="later") if n in postponed else v for n, v in enumerate(verdicts, 1)]
        untracked = _untrack_ignored(ctx, wt.path, to_fix) if wt else {}
        if wt and any(v["verdict"] == FIX for v in to_fix):
            addressed, skipped, sid = fix_turn(ctx, mr, threads, to_fix, repo, sid, eng)
            if addressed is None:
                coder_failed, addressed = True, {}
                ctx.log.warn(f"{mr['id']}: кодер не ответил — треды на правку повторю в следующий прогон")
                _wake_again(ctx, mr)
            for n, why in skipped.items():
                ctx.log.info(f"фикс #{n} пропущен: {why[:120]}")
        if not coder_failed:
            for n, done in untracked.items():  # git rm --cached сделал оркестратор — пункт закрыт им
                addressed[n] = "; ".join(x for x in (done, addressed.get(n, "")) if x)
                skipped.pop(n, None)
        box = {"sid": sid}
        repair = work.repairer(ctx, eng, box, repo, "fix-repair", mr["project"], wt.path) if wt else None
        infra_key = f"land.infra.{mr['id']}"
        if not ctx.dry_run:
            ctx.ledger.set_state(infra_key, "")  # причина красной — только этой посадки
        pushed, sha = (
            _land(ctx, mr, wt, bool(addressed), _commit_msg(threads, addressed), repair=repair) if wt else (False, "")
        )
        # среда сборки упала — треды не помечаются, правку повторит обычный прогон (не будим: среду чинят не за минуту)
        env_failed = "" if pushed else ctx.ledger.get_state(infra_key, "") or ""
        sid = box["sid"]
        # разделение MR — после правок (режем уже поправленную голову), одно за прогон
        splits = {}
        split_n = next((n for n, v in enumerate(verdicts, 1) if v["verdict"] == SPLIT), 0)
        if split_n and wt:
            if pushed:
                wt.remote_sha = git.rev_parse(wt.path, "HEAD")  # lease — от нашей только что запушенной правки

            def fixer(files, log, sid0=sid):
                prompt = prompts.render(
                    "gitlab_comments.split_fix", repo=repo, files="\n".join(f"- {f}" for f in files), log=log
                )
                data, _ = _turn(ctx, prompt, sid=sid0, agent=DEV, tag="split", eng=eng)
                return isinstance(data, dict) and bool(data.get("done")) and git.dirty(wt.path)

            splits[split_n] = splitter.run(ctx, mr, wt, verdicts[split_n - 1], fixer=fixer)
            ctx.log.info(f"split {mr['id']}: {splits[split_n]}")
        if pushed and not ctx.dry_run:  # правка в ветке — ответы по ней переживут обрыв хода (_flush_pending)
            _save_pending(ctx, mr, threads, addressed, sha)
        if sid:
            if ctx.dry_run:  # сессию с откатанной правкой в ledger не пишем — только транскрипт
                eng.dump_session(sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-fixcomments-{ctx.run_id}.md"))
                ctx.log.info(f"[dry] сессия {eng.name} {sid}")
            else:
                save_session(ctx, key, sid, "fixcomments", eng)
            ctx.ledger.audit("gitlab_comments.session", mr["id"], "ok", sid, run_id=ctx.run_id)
    r = _Landed(sha, pushed or (ctx.dry_run and bool(sha)), addressed, skipped, postponed, splits, coder_failed)
    r.env_failed = env_failed if wt else ""
    if wt and pushed and not ctx.dry_run:
        r.files = _commit_files(wt.path)
    # описание — до ответов: ответ упоминает правку описания, только если она реально прошла
    r.desc_done = _describe(ctx, mr, verdicts, r, sid, eng)
    count, links = _reply_threads(ctx, mr, threads, verdicts, r)
    if not ctx.dry_run:
        ctx.ledger.set_state(_pending_key(mr), "")  # ответы разосланы
    _report(ctx, mr, links, r)
    ctx.log.info(
        f"fix {mr['id']}: fix={count[FIX]} answer={count[ANSWER]} human={count[HUMAN]} ignore={count['skip']} "
        f"ответов={count['posted']} push={'да' if pushed else 'нет'}"
    )
    return {
        "mr": mr["id"],
        "fixed": count[FIX],
        "answered": count[ANSWER],
        "human": count[HUMAN],
        "skipped": count["skip"],
        "pushed": pushed,
        "replied": count["posted"],
    }


def _save_pending(ctx, mr, threads, addressed: dict, sha: str) -> None:
    """Ответы по запушенной правке — в ledger до рассылки: обрыв хода не теряет их (_flush_pending)."""
    done = {threads[n - 1]["id"]: (n, threads[n - 1]) for n in addressed if 0 < n <= len(threads)}
    state = {
        "sha": sha,
        "items": {tid: f"Поправил в {sha}: {addressed[n].rstrip('.')}." for tid, (n, _) in done.items()},
        "last": {tid: str(t.get("last_note_id", "")) for tid, (_, t) in done.items()},
    }
    ctx.ledger.set_state(_pending_key(mr), json.dumps(state, ensure_ascii=False))


def _describe(ctx, mr, verdicts, r: _Landed, sid: str, eng) -> bool:
    """Правка описания MR по тому, что реально в ветке: desc у fix — когда правка легла (иначе описание
    расходится с кодом), у split — когда разделение вышло, у answer/прочих — как есть. → описание поправлено."""
    notes = [
        v["desc"]
        for n, v in enumerate(verdicts, 1)
        if v["desc"]
        and n not in r.postponed
        and (v["verdict"] != FIX or (r.landed and n in r.addressed))
        and (v["verdict"] != SPLIT or (r.splits.get(n) or {}).get("ok"))
    ]
    done = [r.addressed[n] for n in sorted(r.addressed)] if r.landed else []
    return _update_description(ctx, mr, notes, sid, done, eng) if (notes or done) and sid else False


def _final(ctx, mr, n: int, t: dict, v: dict, r: _Landed) -> tuple[str, str, dict] | None:
    """Итоговый вердикт треда после правки и разделения → (вердикт, ответ, v); None — тред отложен на следующий
    прогон (без ответа и дедупа). Правка не легла / разделение не вышло / «в другом MR» не нашлось — человеку."""
    verdict, reply = v["verdict"], v["reply"]
    where = _origin(mr, t["id"])
    if n in r.postponed:  # сверх лимита правок
        ctx.log.info(f"итог {where}: fix отложен (лимит правок за ход)")
        return None
    if verdict == FIX:
        missing = _not_in_commit(v.get("task", ""), r.files)
        if n in r.addressed and r.landed and missing:
            # 07.12 tlr!61: кодер «вернул двойные пробелы» в README, правка схлопнулась (README не в коммите), а в тред
            # ушло «Поправил в e68f485d» — отчёт кодера сверяем с коммитом
            ctx.log.info(f"итог {where}: fix не в коммите ({', '.join(missing)})")
            return HUMAN, "", {**v, "why": f"кодер отчитался, но {', '.join(missing)} в коммите {r.sha} не изменён"}
        if n in r.addressed and r.landed:
            reply = f"Поправил в {r.sha}: {r.addressed[n].rstrip('.')}."
            if v["deferred"]:
                reply += f"\n\nОстаётся (не закрыто этим MR, к обсуждению): {v['deferred']}"
            if v.get("elsewhere"):  # правка легла здесь — соседние MR в очередь work (не легла — не трогаем)
                more, why = _elsewhere(ctx, mr, t, v)
                if more:
                    reply += f"\n\n{more}"
                else:
                    why = _short(f"здесь поправил, в других MR не взял: {why}", 300)
                    core.to_human(ctx, mr, _thread_link(mr, t), why, once=f"fcx:{where}")
        elif r.coder_failed:  # ход кодера сорвался — не человеку: следующий прогон повторит
            ctx.log.info(f"итог {where}: fix отложен (кодер не ответил)")
            return None
        elif r.env_failed:
            # 05.12 lmb!201: conan без профиля — три правки ушли «человеку» и пометились сделанными навсегда;
            # сбой среды не решение по треду: без ответа и дедупа, следующий прогон повторит (work.land уже сообщил мне)
            ctx.log.info(f"итог {where}: fix отложен (среда: {r.env_failed[:120]})")
            return None
        else:  # кодер пропустил / правки нет / сборка красная
            verdict = HUMAN
    if verdict == HUMAN and n in r.addressed and r.landed:  # часть треда (git rm --cached) сделал оркестратор
        v = {**v, "why": f"{r.addressed[n]} — в {r.sha}. Остальное: {v.get('why', '')}"}
    if verdict == SPLIT:
        if n not in r.splits:  # одно разделение за прогон
            ctx.log.info(f"итог {where}: split отложен (одно за прогон)")
            return None
        s = r.splits[n]
        if s.get("ok"):
            me_n = mr["id"].rsplit("!", 1)[-1]
            how = (
                " (в целевую ветку, собирается отдельно)"
                if s["mode"] == "раздельно"
                else f" (поверх !{me_n}, вливать после него)"
            )
            target = f"в {s['mr']}{how}" if s.get("mr") else "в отдельный MR"
            reply = (
                f"Разделил: {v.get('title') or 'вторая часть'} — {target}; здесь в {s['sha']} эти файлы "
                f"({len(s['files'])}) вернул как в целевой ветке." + (f"\n\n{v['reply']}" if v["reply"] else "")
            )
        else:
            v, verdict = {**v, "why": f"разделение не вышло: {s.get('why', '')}"}, HUMAN
    if verdict == ELSEWHERE:
        reply, why = _elsewhere(ctx, mr, t, v)
        if not reply:
            v, verdict = {**v, "why": why}, HUMAN
    return verdict, reply, v


_TASK_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w-]+\.[A-Za-z]{1,5})(?::\d+(?:-\d+)?)?(?=[\s:,;)»]|$)")


def _not_in_commit(task: str, files: list) -> list[str]:
    """Файлы из задания правки, ни один из которых не изменён в коммите → их список ([] — есть хоть один или
    коммит неизвестен). Задание может назвать путь короче репо-пути — сравнение по хвосту."""
    named = list(dict.fromkeys(_TASK_PATH.findall(task or "")))
    if not files or not named:
        return []
    hit = any(f == p or f.endswith("/" + p) or p.endswith("/" + f) for p in named for f in files)
    return [] if hit else named


_RM_CACHED = re.compile(r"git rm (?:-\w+ )*--cached(?: -\w+)*\s+(?:--\s+)?`?([\w./-]+)`?")


def _untrack_ignored(ctx, path: str, verdicts: list[dict]) -> dict[int, str]:
    """Задание «git rm --cached <файл>» (файл есть в .gitignore, но закоммичен) делает сам оркестратор: у кодера в
    песочнице git не запускается, а правкой файлов индекс не изменить (08.12 tlr!61: CMakeUserPresets.json — «запуск
    команды не одобрен» → к человеку). Только отслеживаемые и игнорируемые файлы — иначе задание остаётся кодеру.
    Кодеру — пометка, что сделано. Human-тред — команда из why (смешанный тред: остальное владельцу, с пометкой).
    → {n: что сделано}."""
    from orchestrator.services.vcs.repo import git as run_git

    if ctx.dry_run:
        return {}
    done: dict[int, str] = {}
    for n, v in enumerate(verdicts, 1):
        if v["verdict"] not in (FIX, HUMAN):  # human: тред смешанный — остальное владельцу, git rm сделаю тут
            continue
        gone = []
        text = (v.get("task") if v["verdict"] == FIX else v.get("why")) or ""
        for f in dict.fromkeys(_RM_CACHED.findall(text)):
            tracked = run_git(path, "ls-files", "--error-unmatch", "--", f).returncode == 0
            ignored = run_git(path, "check-ignore", "-q", "--no-index", "--", f).returncode == 0
            if tracked and ignored and run_git(path, "rm", "-q", "--cached", "--", f).returncode == 0:
                gone.append(f)
        if gone:
            names = ", ".join(gone)
            ctx.log.info(f"фикс #{n}: git rm --cached {names} — сделал оркестратор")
            done[n] = f"убрал из репы {names} (он в .gitignore, на диске остался)"
            if v["verdict"] == FIX:
                v["task"] += f"\n(git rm --cached {names} уже сделал оркестратор — не повторяй; остальное — как в задании.)"
    return done


def _commit_files(path: str) -> list[str]:
    """Файлы последнего коммита в чекауте."""
    from orchestrator.services.vcs.repo import git as run_git

    return run_git(path, "diff", "--name-only", "HEAD~1", "HEAD").stdout.split()


def _reply_threads(ctx, mr, threads, verdicts, r: _Landed) -> tuple[collections.Counter, dict]:
    """Ответы в треды MR (fix/answer/split/elsewhere), «человеку» — в ЛС, остальное — только дедуп.
    → (счётчики по вердиктам + skip/posted, id нот ответов по вердиктам — для ссылок в уведомлении)."""
    gl = ctx.services.gitlab
    me = gl.me()
    last = {
        t["id"]: _answered(t, me) and not _owner_decision(ctx, mr, t, me) for t in gl.unresolved_threads(mr["id"])
    }
    head = (gl.get_mr(mr["id"]) or {}).get("sha", "")  # голова после правок этого хода
    count = collections.Counter()
    links = {FIX: [], ANSWER: [], SPLIT: [], ELSEWHERE: []}
    for n, (t, v) in enumerate(zip(threads, verdicts), 1):
        final = _final(ctx, mr, n, t, v, r)
        if final is None:
            continue
        verdict, reply, v = final
        where = _origin(mr, t["id"])
        ctx.log.info(f"итог {where}: {verdict}")
        if verdict in links:
            if v["desc"]:
                reply = _drop_desc_mentions(reply)
                if r.desc_done:
                    reply += "\n\nОписание MR поправлено."  # desc — задание ходу описания, не текст
            if last.get(t["id"]) and not t.get("command_id"):  # уже ответили (гонка/повтор) — не дублируем
                _mark(ctx, mr, t)
                continue
            if ctx.dry_run:
                ctx.log.info(f"[dry] ответ {where}:\n{reply}")
            posted = ctx.effect(
                "reply thread",
                where,
                lambda t=t, reply=reply: _reply(gl, mr, t["id"], reply),
                audit=f"gitlab_comments.{verdict}",
                audit_target=mr["id"],
                detail=reply[:80],
            )
            nid = posted or t.get("last_note_id", "")
            if nid is not None:
                count["posted"] += 1
                links[verdict].append(nid)
                if verdict == ELSEWHERE and posted and not ctx.dry_run:
                    # 05.12 adcu!3047: «Взял» ушёл мимо хода — итог работы (status.finish) не знал, что править, и
                    # завёл вторую ноту. Запоминаем свою свежую ноту: «Взял…» правится на итог.
                    status.remember_ack(ctx, status.gl(mr["id"], t["id"]), posted)
            count[verdict] += 1
        elif verdict == HUMAN:  # в GitLab не пишем
            ctx.ledger.audit("gitlab_comments.human", mr["id"], "ok", t["id"][:8], run_id=ctx.run_id)
            why = (
                r.skipped.get(n)
                or v.get("why")
                or (v["task"] and f"правка не легла: {v['task']}")
                or v["reply"]
                or "триаж: решать тебе"
            )
            core.to_human(
                ctx, mr, _thread_link(mr, t), _short(why, 300), once=f"fc:{where}:{t.get('last_note_id', '')}"
            )
            if not ctx.dry_run:  # мой следующий ответ в треде — решение (_owner_decision)
                ctx.ledger.set_state(_handed_key(mr, t), str(t.get("last_note_id", "")))
                ctx.ledger.set_state(_head_key(mr, t), head)  # новый коммит — пересмотр (_head_moved)
            count[HUMAN] += 1
        else:
            count["skip"] += 1
        if verdict != HUMAN and not ctx.dry_run and ctx.ledger.get_state(_handed_key(mr, t), ""):
            ctx.ledger.set_state(_handed_key(mr, t), "")  # решение выполнено — тред снова обычный
            ctx.ledger.set_state(_head_key(mr, t), "")
        _mark(ctx, mr, t)
    return count, links


def _report(ctx, mr, links: dict, r: _Landed) -> None:
    """Строка «что сделал» по MR для уведомления: ссылки на ответы и разделения."""
    parts = [
        ctx.links(mr, links[verdict], label, after)
        for verdict, label, after in (
            (FIX, "поправил", f" в {r.sha[:8]}"),
            (ANSWER, "ответил", ""),
            (ELSEWHERE, "взял правки в другие MR", ""),
        )
        if links[verdict]
    ]
    parts += [f"разделил по ревью → {s['mr']} ({s['mode']})" for s in r.splits.values() if s.get("ok") and s.get("mr")]
    if parts:
        ctx.report(mr, "; ".join(parts))


def _hold(ctx, mr, t, v) -> dict:
    """Ревьюер/я попросили пока не править: пауза на MR (inbox/hold), тред паузы — мне строкой, остальные треды не
    трогаем и не помечаем — после снятия паузы их разберёт следующий прогон."""
    why = v.get("reply") or v.get("task") or "просят пока ничего не править"
    holds.put(ctx, mr, t, why)
    ctx.log.info(f"{mr['id']}: пауза по просьбе {t.get('last_author', '?')} — правок нет: {why[:100]}")
    core.to_human(
        ctx,
        mr,
        _thread_link(mr, t),
        _short(f"MR на паузе, демон не правит: {why}", 140),
        once=f"hold:{_origin(mr, t['id'])}:{t.get('last_note_id', '')}",
    )
    _mark(ctx, mr, t)
    return {"mr": mr["id"], "fixed": 0, "answered": 0, "human": 1, "skipped": 0, "pushed": False, "replied": 0}


def _elsewhere(ctx, mr, t, v) -> tuple[str, str]:
    """Правки по треду в других моих MR (act.queue_fixes), итог «Сделал» придёт в этот тред; что не правка или MR не
    нашёлся — одной строкой ко мне. → (ответ в тред, '' | почему всё ко мне)."""
    from orchestrator.agents.inbox import act

    taken, left = act.queue_fixes(
        ctx,
        v["elsewhere"],
        status.gl(mr["id"], t["id"]),
        f"{_origin(mr, t['id'])}:{t.get('last_note_id', '')}",
        owner=t.get("last_voice") in ("me", "ai:review"),
        here=mr["id"],
        note=f"\n(по ревью {_who(t, mr)} в {mr['id']})",
    )
    left = ([v["human"]] if v.get("human") else []) + left
    if not taken:
        return "", "; ".join(left)[:300] or "правки в других MR не взяты"
    if left:
        core.to_human(ctx, mr, _thread_link(mr, t), _short("; ".join(left), 200), once=f"fcx:{_origin(mr, t['id'])}")
    took = "; ".join(f"{lbl} — {task.rstrip('.')}" for lbl, task, _ in taken)
    reply = f"Взял: {took}. Отпишусь здесь, как запушу."
    if left:
        reply += "\n\nОстальное — за мной: " + "; ".join(x.split(" (")[0] for x in left) + "."
    return reply, ""


def _commit_msg(threads, addressed) -> str:
    """Сообщение коммита правок: заголовок + пункт на тред (где, кто — что сделано). Пункт целиком (до 600
    симв.), перенос по 72: обрезка на 100 давала «процесс, о которо…» — по истории не понять, что поменялось."""
    import textwrap

    lines = [
        "\n".join(
            textwrap.wrap(
                f"- {_who(threads[n - 1])}: {_short(addressed[n], 600)}",
                72,
                subsequent_indent="  ",
                break_long_words=False,
                break_on_hyphens=False,
            )
        )
        for n in sorted(addressed)
        if 0 < n <= len(threads)
    ]
    head = f"fix: review comments ({len(lines)})" if lines else "fix: address review comments"
    return head + ("\n\n" + "\n".join(lines) if lines else "")


_land = work.land  # посадка правки — общая (agents/work.py)


def report(ctx, results):
    results = [r for r in results if r]
    s = {k: sum(r.get(k, 0) for r in results) for k in ("fixed", "answered", "human", "skipped", "replied")}
    ctx.log.info(
        f"gitlab-comments готово: MR={len(results)} правка={s['fixed']} ответ={s['answered']} "
        f"человеку={s['human']} пропуск={s['skipped']}"
    )
    return {"mrs": len(results), **s, "details": results}


gitlab_comments = registry.pipeline(
    "gitlab_comments",
    [
        select_my_mrs,
        Filter(lambda m: m.get("mine") and any(not t.get("resolved") for t in m.get("threads", []))),
        Limit(
            lambda ctx: ctx.settings.get("review.max_mrs_per_run", 3),
            rest=lambda ctx, mrs: [_wake_again(ctx, m) for m in mrs],
        ),
        ForEach(gitlab_comments_one, on_error="collect"),
        report,
    ],
)
