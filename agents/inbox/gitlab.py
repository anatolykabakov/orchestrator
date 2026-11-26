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

Реплики «@qwen …» в тредах моих MR (пайплайн gitlab_chat, джоба gitlab-chat раз в 5 мин) — тот же адаптер,
но ход СВОБОДНЫЙ (промпт chat.mr), не триаж. В МОём MR с тикетом — ход сессии задачи (orc-reader, без
форка: разговор — часть задачи); иначе своя сессия треда (glthread-…) в чекауте MR. Дедуп glc =
mr#discussion#last_note_id; ответы помечены AGENT_MARK и не двигают состояние треда; qwen_threads отдаёт
только треды, которые начал ты.
"""

from __future__ import annotations

import json
import os
import re
import time
from contextlib import ExitStack

from orchestrator.core import Filter, ForEach, Limit, Produce, registry
from orchestrator.core.errors import SkipItem
from orchestrator.services.vcs.repo import RepoBusy, ensure_repo, repo_lock
from orchestrator.services.vcs.repo import discard
from orchestrator.agents import prompts, work
from orchestrator.agents.taskctx import (
    DEV,
    handoff_note,
    READER,
    engine,
    delta_note,
    lockdir,
    open_task_session,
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
from orchestrator.agents.inbox import bg_watch, core
from orchestrator.agents.inbox import hold as holds
from orchestrator.agents.inbox import split as splitter

FIX = "fix"
SPLIT = splitter.SPLIT  # вынести часть MR в отдельный MR (просьба ревьюера «резать»)
ELSEWHERE = "elsewhere"  # замечание в этом MR, правки — в других моих MR (кросс-репо, navigation!418 → lmb!182)
ANSWER, HUMAN, IGNORE = core.ANSWER, core.HUMAN, core.IGNORE


def _origin(mr, tid):
    return f"{mr['id']}#{tid}"


def _seen_key(mr, t):
    return f"{mr['id']}#{t['id']}#{t.get('last_note_id', '')}"


def _actionable(ctx, mr):
    """Треды, ждущие меня: открыт, последний коммент не мой, вердикт на этом состоянии не вынесен."""
    gl = ctx.services.gitlab
    me = getattr(gl, "me", lambda: "")()
    out = []
    for t in gl.unresolved_threads(mr["id"]):
        if _answered(t, me) or core.seen(ctx, "fc_seen", _seen_key(mr, t)) or _qwen_command(ctx, t, me):
            continue
        if _acknowledgement(t, me):
            # 23.11 (ревью сессий appware!377, ход 5): тред, где последнее — короткое «ок/спасибо/согласен» без
            # вопроса, давал ход модели на 6,8 тыс. знаков с итогом ignore; такое — мимо модели
            ctx.log.info(f"{mr['id']}: тред {t['id'][:8]} — одобрение без вопроса, пропускаю")
            core.mark(ctx, "fc_seen", _seen_key(mr, t))
            continue
        out.append(t)
    return out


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
    return bool(_ACK.match(body)) and not re.search(r"(?i)\b(но|but|however|только|please|пожалуйста|надо|нужно)\b", body)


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
    if verdict == ELSEWHERE:
        out["elsewhere"] = [
            {"mr": str(f.get("mr") or "").strip(), "task": str(f.get("task") or "").strip()}
            for f in (item.get("elsewhere") or [])
            if isinstance(f, dict) and str(f.get("task") or "").strip()
        ]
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
            ln for ln in difflib.unified_diff(prev.splitlines(), text.splitlines(), lineterm="", n=0)
            if not ln.startswith(("---", "+++", "@@"))
        ]
        body = "\n".join(diff)
        if body and len(body) < len(text) // 2:
            return f"(описание MR изменилось с прошлого хода этой сессии — изменения, «-» убрано, «+» добавлено):\n{body}"
    return text if len(text) <= DESC_CAP else text[:DESC_CAP] + f"\n… (описание обрезано: {len(text)} знаков; целиком — mr_info)"


def triage_turn(ctx, mr, threads, repo, sid, eng=None):
    """Ход 1: вердикт по каждому треду → ([norm по порядку тредов], sid)."""
    eng = eng or ctx.services.opencode
    ticket = parent_ticket(mr)
    rb = getattr(ctx.services, "runbooks", None)  # карта кода проекта — быстрее ориентироваться
    runbook, sent = prompts.runbooks_once(ctx, sid, [rb.item(mr["project"])] if rb else [])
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
        again, sid = work.finish(ctx, eng or ctx.services.opencode, sid, agent, "triage")
        data = again if isinstance(again, dict) and isinstance(again.get("items"), list) else data
        if not isinstance(data.get("items"), list):
            ctx.log.info(f"триаж {mr['id']}: разборного итога нет — треды человеку")
    prompts.mark_sent(ctx, sid, sent + sent2 + sent3)
    by_n = core.by_n(data, _norm)
    empty = {"verdict": HUMAN, "task": "", "deferred": "", "reply": "", "desc": ""}
    return [by_n.get(n, empty) for n in range(1, len(threads) + 1)], sid


def fix_turn(ctx, mr, threads, verdicts, repo, sid, eng=None):
    eng = eng or ctx.services.opencode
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
    if not (notes or done) or not body or not hasattr(gl, "set_description"):
        return False
    lst = lambda xs: "\n".join(f"- {x}" for x in xs) or "- (нет)"  # noqa: E731
    # чистая сессия: всё нужное (замечания, что сделано, тело) — в промпте; история задачи ему не нужна
    # (аудит сессий 21.11: описание MR стартовало со 146 тыс. токенов истории при 0 вызовов инструментов)
    final, _ = (eng or ctx.services.opencode).run(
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


@registry.agent("gitlab_comments.select")
def select_my_mrs(ctx, _p):
    """Полный обход моих MR раз в 2 ч; между ними — только MR с новыми репликами (watch: mr.note / mr.new)."""
    from orchestrator.agents.care.events import wake

    gl = ctx.services.gitlab
    if getattr(gl, "targets", None):  # явный --mr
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
        pend = json.loads(ctx.ledger.get_state(_pending_key(mr), "") or "{}")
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


@registry.agent("gitlab_comments.one_mr")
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


def _gitlab_comments_one(ctx, mr):
    gl, git = ctx.services.gitlab, ctx.services.git
    h = holds.active(ctx, mr)
    if h:
        raise SkipItem(f"{mr['id']}: на паузе по просьбе {h.get('who', '?')} — {h.get('why', '')[:80]}")
    threads = _flush_pending(ctx, mr, _actionable(ctx, mr))
    if not threads:
        raise SkipItem(f"{mr['id']}: нет тредов, ждущих меня")
    key, _ = core.session_for(core.Request("gitlab", ticket=parent_ticket(mr), mr=mr), session_key(mr))
    eng = engine(ctx, "gitlab_comments")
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
            ctx.log.info(f"триаж {_origin(mr, t['id'])}: {v['verdict']} {v['task'][:100]}")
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
        if wt and any(v["verdict"] == FIX for v in to_fix):
            addressed, skipped, sid = fix_turn(ctx, mr, threads, to_fix, repo, sid, eng)
            if addressed is None:
                coder_failed, addressed = True, {}
                ctx.log.warn(f"{mr['id']}: кодер не ответил — треды на правку повторю в следующий прогон")
                _wake_again(ctx, mr)
            for n, why in skipped.items():
                ctx.log.info(f"фикс #{n} пропущен: {why[:120]}")
        box = {"sid": sid}
        repair = work.repairer(ctx, eng, box, repo, "fix-repair", mr["project"], wt.path) if wt else None
        pushed, sha = (
            _land(ctx, mr, wt, bool(addressed), _commit_msg(threads, addressed), repair=repair) if wt else (False, "")
        )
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
            ctx.ledger.set_state(
                _pending_key(mr),
                json.dumps(
                    {
                        "sha": sha,
                        "items": {
                            threads[n - 1]["id"]: f"Поправил в {sha}: {addressed[n].rstrip('.')}."
                            for n in addressed
                            if 0 < n <= len(threads)
                        },
                        "last": {
                            threads[n - 1]["id"]: str(threads[n - 1].get("last_note_id", ""))
                            for n in addressed
                            if 0 < n <= len(threads)
                        },
                    },
                    ensure_ascii=False,
                ),
            )
        if sid:
            if ctx.dry_run:  # сессию с откатанной правкой в ledger не пишем — только транскрипт
                eng.dump_session(sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-fixcomments-{ctx.run_id}.md"))
                ctx.log.info(f"[dry] сессия {getattr(eng, 'name', 'opencode')} {sid}")
            else:
                save_session(ctx, key, sid, "fixcomments", eng)
            ctx.ledger.audit("gitlab_comments.session", mr["id"], "ok", sid, run_id=ctx.run_id)
    # описание — до ответов: ответ упоминает правку описания, только если она реально прошла
    landed = pushed or (ctx.dry_run and bool(sha))  # правка реально в ветке (dry — зелёная)
    # описание правим только по тому, что реально в ветке: desc у fix — когда правка легла
    # (иначе описание расходится с кодом), у answer/прочих — как есть
    notes = [
        v["desc"]
        for n, v in enumerate(verdicts, 1)
        if v["desc"]
        and n not in postponed
        and (v["verdict"] != FIX or (landed and n in addressed))
        and (v["verdict"] != SPLIT or (splits.get(n) or {}).get("ok"))
    ]
    done = [addressed[n] for n in sorted(addressed)] if landed else []
    desc_done = _update_description(ctx, mr, notes, sid, done, eng) if (notes or done) and sid else False

    me = getattr(gl, "me", lambda: "")()
    last = {t["id"]: _answered(t, me) for t in gl.unresolved_threads(mr["id"])}
    n_fix = n_ans = n_human = n_skip = posted = 0
    links = {FIX: [], ANSWER: [], SPLIT: [], ELSEWHERE: []}  # id нот ответов — строка уведомления со ссылками
    for n, (t, v) in enumerate(zip(threads, verdicts), 1):
        verdict, reply = v["verdict"], v["reply"]
        if n in postponed:  # сверх лимита правок — не отвечаем и не в дедуп: возьмёт следующий прогон
            ctx.log.info(f"итог {_origin(mr, t['id'])}: fix отложен (лимит правок за ход)")
            continue
        if verdict == FIX:
            if n in addressed and (pushed or (ctx.dry_run and sha)):
                reply = f"Поправил в {sha}: {addressed[n].rstrip('.')}."
                if v["deferred"]:
                    reply += f"\n\nОстаётся (не закрыто этим MR, к обсуждению): {v['deferred']}"
            elif coder_failed:  # ход кодера сорвался — не человеку и не в дедуп: следующий прогон повторит
                ctx.log.info(f"итог {_origin(mr, t['id'])}: fix отложен (кодер не ответил)")
                continue
            else:  # кодер пропустил / правки нет / сборка красная — человеку
                verdict = HUMAN
        if verdict == SPLIT:
            if n not in splits:  # одно разделение за прогон — остальные следующим, без ответа и дедупа
                ctx.log.info(f"итог {_origin(mr, t['id'])}: split отложен (одно за прогон)")
                continue
            r = splits[n]
            if r.get("ok"):
                me_n = mr["id"].rsplit("!", 1)[-1]
                how = (
                    " (в целевую ветку, собирается отдельно)"
                    if r["mode"] == "раздельно"
                    else f" (поверх !{me_n}, вливать после него)"
                )
                where = f"в {r['mr']}{how}" if r.get("mr") else "в отдельный MR"
                reply = (
                    f"Разделил: {v.get('title') or 'вторая часть'} — {where}; здесь в {r['sha']} эти файлы "
                    f"({len(r['files'])}) вернул как в целевой ветке."
                    + (f"\n\n{v['reply']}" if v["reply"] else "")
                )
            else:
                v = {**v, "why": f"разделение не вышло: {r.get('why', '')}"}
                verdict = HUMAN
        if verdict == ELSEWHERE:
            reply, why = _elsewhere(ctx, mr, t, v)
            if not reply:
                v, verdict = {**v, "why": why}, HUMAN
        ctx.log.info(f"итог {_origin(mr, t['id'])}: {verdict}")
        if verdict in (FIX, ANSWER, SPLIT, ELSEWHERE):
            if v["desc"]:
                reply = _drop_desc_mentions(reply)
            if desc_done and v["desc"]:
                reply += "\n\nОписание MR поправлено."  # desc — задание ходу описания, не текст
            if last.get(t["id"]):  # уже ответили (гонка/повтор) — не дублируем
                _mark(ctx, mr, t)
                continue
            if ctx.dry_run:
                ctx.log.info(f"[dry] ответ {_origin(mr, t['id'])}:\n{reply}")
            nid = ctx.effect(
                "reply thread",
                _origin(mr, t["id"]),
                lambda t=t, reply=reply: _reply(gl, mr, t["id"], reply) or t.get("last_note_id", ""),
                audit=f"gitlab_comments.{verdict}",
                audit_target=mr["id"],
                detail=reply[:80],
            )
            if nid is not None:
                posted += 1
                links[verdict].append(nid)
            n_fix += verdict == FIX
            n_ans += verdict == ANSWER
        elif verdict == HUMAN:  # в GitLab не пишем
            ctx.ledger.audit("gitlab_comments.human", mr["id"], "ok", t["id"][:8], run_id=ctx.run_id)
            why = (
                skipped.get(n)
                or v.get("why")
                or (v["task"] and f"правка не легла: {v['task']}")
                or v["reply"]
                or "триаж: решать тебе"
            )
            core.to_human(
                ctx,
                mr,
                _thread_link(mr, t),
                _short(why, 100),
                once=f"fc:{_origin(mr, t['id'])}:{t.get('last_note_id', '')}",
            )
            n_human += 1
        else:
            n_skip += 1
        _mark(ctx, mr, t)
    if not ctx.dry_run:
        ctx.ledger.set_state(_pending_key(mr), "")  # ответы разосланы
    parts = []
    if links[FIX]:
        parts.append(ctx.links(mr, links[FIX], "поправил", f" в {sha[:8]}"))
    if links[ANSWER]:
        parts.append(ctx.links(mr, links[ANSWER], "ответил"))
    if links[ELSEWHERE]:
        parts.append(ctx.links(mr, links[ELSEWHERE], "взял правки в другие MR"))
    for r in splits.values():
        if r.get("ok") and r.get("mr"):
            parts.append(f"разделил по ревью → {r['mr']} ({r['mode']})")
    if parts:
        ctx.report(mr, "; ".join(parts))
    ctx.log.info(
        f"fix {mr['id']}: fix={n_fix} answer={n_ans} human={n_human} ignore={n_skip} "
        f"ответов={posted} push={'да' if pushed else 'нет'}"
    )
    return {
        "mr": mr["id"],
        "fixed": n_fix,
        "answered": n_ans,
        "human": n_human,
        "skipped": n_skip,
        "pushed": pushed,
        "replied": posted,
    }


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
    """Правки по треду в других моих MR: каждая — в очередь work своего MR (рамка fix_my_mr, сессия того MR), итог
    «Сделал» придёт в этот тред. Что не правка (ревьюеры, мерж, пин после релиза) или MR не нашёлся — одной строкой
    ко мне. → (ответ в тред, '' | почему всё ко мне)."""
    from orchestrator.agents.inbox import act, sessions

    _, index = sessions.catalog(ctx)
    me = t.get("last_voice") in ("me", "ai:review")
    taken, left = [], [v["human"]] if v.get("human") else []
    for n, f in enumerate(v["elsewhere"], 1):
        key = sessions.match(index, f["mr"])
        tgt = sessions.target(index, key, {}) if key.startswith("mr:") else None
        if not tgt or not tgt["mr"]:
            left.append(f"{f['mr'] or '?'}: {f['task'][:120]} (MR не нашёлся среди моих открытых)")
            continue
        if tgt["mr"]["id"] == mr["id"]:
            left.append(f"{f['task'][:120]} (это сам MR — правка здесь, не в другом)")
            continue
        pd = act.policy(
            ctx, {"verdict": "fix", "task": f["task"], "reply": "", "why": "", "mr": ""}, owner=me, mr=tgt["mr"],
            ticket=tgt["ticket"],
        )
        if pd["verdict"] != "fix":
            left.append(f"{tgt['label']}: {f['task'][:120]} ({pd.get('why', '')[:80]})")
            continue
        act.queue_work(
            ctx,
            f"{_origin(mr, t['id'])}:{t.get('last_note_id', '')}#{n}",
            [
                {
                    "n": 1,
                    "task": f"{f['task']}\n(по ревью {_who(t, mr)} в {mr['id']})",
                    "to": act.to_gl(mr["id"], t["id"]),
                }
            ],
            skey=tgt["skey"],
            ticket=tgt["ticket"],
            mr=tgt["mr"],
        )
        taken.append((tgt["mr"]["id"].rsplit("/", 1)[-1], f["task"]))
    if not taken:
        return "", "; ".join(left)[:300] or "правки в других MR не взяты"
    if left:
        core.to_human(ctx, mr, _thread_link(mr, t), _short("; ".join(left), 200), once=f"fcx:{_origin(mr, t['id'])}")
    reply = "Взял: " + "; ".join(f"{lbl} — {task.rstrip('.')}" for lbl, task in taken) + ". Отпишусь здесь, как запушу."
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


@registry.agent("gitlab_comments.report")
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
        Produce(lambda ctx: None),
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


# ---------------------------------------------------------------------------
# «@qwen …» в тредах моих MR — свободный ход (бывший agents/gitlab_chat.py)
# ---------------------------------------------------------------------------


def _chat_key(item) -> str:
    return f"{item['mr']['id']}#{item['id']}#{item['last_note_id']}"  # дедуп glc — прежний


@registry.agent("gitlab_chat.poll")
def chat_poll(ctx, _params):
    gl = ctx.services.gitlab
    if not hasattr(gl, "qwen_threads"):
        ctx.log.info("gitlab_chat: gitlab недоступен — пропуск")
        return []
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    found = gl.qwen_threads(trigger, limit=ctx.settings.get("gitlab_chat.poll_limit", 10))
    fresh = [m for m in found if not core.seen(ctx, "glc", _chat_key(m))]
    # фон, запущенный прошлыми ходами (стенд, A/B): упал — ответ в тред тут же; готов — продолжение хода
    cont = bg_watch.due(ctx, trigger, seen=lambda k: core.seen(ctx, "glc", k))
    if cont:
        ctx.log.info(f"gitlab_chat: фон готов — продолжаю в {len(cont)} тредах")
    ctx.log.info(f"gitlab_chat: {len(found)} с «{trigger}», {len(fresh)} новых")
    return cont + fresh  # продолжения первыми: их ждут дольше


@registry.agent("gitlab_chat.handle_one")
def chat_one(ctx, item):
    with ExitStack() as stack:  # repo_lock чекаута MR — до конца ответа
        return _chat(ctx, item, stack)


def _chat(ctx, item, stack):
    gl = ctx.services.gitlab
    mr = item["mr"]
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    query = item["text"].replace(trigger, "").strip()
    if not query:
        raise SkipItem(f"{mr['id']}#{item['id']}: пустой запрос")
    ticket = parent_ticket(mr)
    req = core.Request(
        "gitlab_chat", text=query, ticket=ticket, mr=mr, reply_to=item["id"], dedup_key=_chat_key(item), raw=item
    )
    skey, task_chat = core.session_for(
        req, "opencode.session.glthread-" + re.sub(r"\W+", "-", f"{mr['id']}-{item['id']}")
    )
    from orchestrator.core.slots import session_busy, session_chain

    busy = task_chat and session_busy(skey, lockdir(ctx))
    if busy:  # в сессии задачи идёт цепочка (задача — часами): ход в форке — видит историю, не вклинивается
        resume, prefix, wt, agent = ctx.ledger.get_state(skey, "") or "", "", workspace(ctx), READER
    elif task_chat:  # мой MR задачи → сессия задачи, под её локом (не вклиниваться в чужую цепочку ходов)
        stack.enter_context(session_chain(skey, lockdir(ctx)))
        resume, prefix = open_task_session(ctx, skey, ticket, mr, "glchat-ctx")
        wt, agent = workspace(ctx), READER
    else:
        resume, prefix, agent = (
            ctx.ledger.get_state(skey, "") or "",
            "",
            "orc-chat",
        )  # не дефолтный агент с полным bash (S2)
        # чекаут демона общий с fix-*/ревью (джобы параллельны): ensure_repo переключает ветку —
        # не посреди чужой сборки. Занят — не ждём (сборка до часа), ответим следующим тиком
        try:
            stack.enter_context(repo_lock(lockdir(ctx), mr["project"], wait=False))
        except RepoBusy as e:
            raise SkipItem(f"{mr['id']}#{item['id']}: {e} — отвечу следующим тиком") from e
        wt = ensure_repo(ctx.settings, gl, mr["project"], mr.get("branch", ""), ctx.log) or os.path.expanduser("~")
    transcript = item.get("transcript") or []
    prompt = prompts.render(
        "chat.mr",
        context=prefix,
        readonly=prompts.text("chat.readonly") + "\n" if task_chat else "",
        mr=mr["id"],
        url=mr.get("web_url", ""),
        ticket=f" — задача {ticket}" if ticket else "",
        history=prompts.block(prompts.render("chat.history", lines="\n\n".join(transcript[-8:]))) if transcript else "",
        query=query,
    )
    try:
        final, sid = ctx.services.opencode.run(
            prompt,
            cwd=wt,
            resume=resume,
            agent=agent,
            stream_path=os.path.join(tracedir(ctx), f"oc-glchat-{ctx.run_id}.jsonl"),
            # сессия задачи — всегда форк: ответ в треде видит историю работы, основную (для действий) не засоряет
            **({"fork": True} if (ctx.dry_run or task_chat) and resume else {}),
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
    answer = (final or "").strip()
    if not answer:  # модель не ответила: повтор следующим тиком, после 3 попыток — честно об этом в тред
        akey = f"glc.attempts.{req.dedup_key}"
        n = int(ctx.ledger.get_state(akey, "0") or 0) + 1
        if not ctx.dry_run:
            ctx.ledger.set_state(akey, str(n))
        if n < int(ctx.settings.get("inbox.chat_attempts", 3)):
            raise RuntimeError(f"модель не ответила (попытка {n}) — повторю")
        answer = f"не получилось ответить: модель не ответила {n} раза подряд — переспроси позже"
    if "<tool_call" in answer or "<|" in answer:  # утечка chat-шаблона qwen — это не ответ
        ctx.log.warn(f"{mr['id']}: шаблонный артефакт вместо ответа")
        answer = "(модель сбойнула формат ответа — переспроси, я на месте)"
    answer = answer[: ctx.settings.get("gitlab_chat.max_reply_chars", 8000)]
    answer = _chat_actions(ctx, mr, item, skey, ticket, answer)  # «fix» — правка в этом MR через очередь work
    watched = bg_watch.remember(ctx, item, query, answer)  # стенд/A/B ещё идёт — демон вернётся в тред сам
    if watched and item.get("bg"):  # промежуточный шаг (фон → новый фон): в тред не пишем, ждём итога
        if sid and not ctx.dry_run and not task_chat:
            ctx.ledger.set_state(skey, sid)
        ctx.log.info(f"gitlab_chat: {mr['id']}#{item['id']} — продолжение запустило {', '.join(watched)}, жду итога")
        core.mark(ctx, "glc", req.dedup_key)
        return {"mr": mr["id"], "thread": item["id"], "silent": watched}
    if watched:
        answer = re.sub(r"(?im)^.*(пингани|пинговни|напомни|переспроси)[^\n]*$", "", answer).strip()
        answer += f"\n\n_Слежу за {', '.join(watched)}: когда закончится — вернусь в этот тред сам._"
    if task_chat:
        pass  # форк — основную сессию задачи не трогаем (контекст, восстановленный open_task_session, в ней уже)
    elif sid and not ctx.dry_run:
        ctx.ledger.set_state(skey, sid)
    out = answer + "\n\n" + getattr(gl, "AGENT_MARK", "")  # подпись: qwen_threads отличит свои реплики
    where = f"{mr['id']}#{item['id']}"
    ctx.effect(
        "gitlab_chat reply",
        where,
        lambda: gl.reply_thread(mr["id"], item["id"], out, role="chat"),
        audit="gitlab_chat.reply",
        detail=query[:60],
    )
    if ctx.dry_run:
        ctx.ledger.audit("gitlab_chat.reply", where, "dry", query[:60], run_id=ctx.run_id)
    core.mark(ctx, "glc", req.dedup_key)
    return {"mr": mr["id"], "thread": item["id"], "chars": len(answer)}


def _chat_actions(ctx, mr, item, skey, ticket, answer: str) -> str:
    """Блок действий в ответе (inbox/mm.actions) через реестр возможностей (agents/capabilities, вход gl): сейчас это
    fix — правка в этом моём MR (очередь work — сборка, push), итог ответом в этот тред GitLab. Действия без
    исполнителя для треда MR не выполняем — остаётся текст. Несколько одинаковых — одним заданием."""
    from orchestrator.agents import capabilities as caps
    from orchestrator.agents.inbox.mm import actions

    text, acts, _ = actions(answer)
    lead = text + "\n\n" if text else ""
    args: dict[str, list[str]] = {}
    for a in acts:
        ((k, v),) = a.items()
        if k in caps.names("gl"):
            args.setdefault(k, []).append(v)
    if not args:
        return text or answer
    notes = []
    for k, vs in args.items():
        call = caps.Call(arg="; ".join(vs), owner=True, mr=mr, item=item, skey=skey, ticket=ticket)
        mode, why = caps.can(ctx, k, call, "gl")
        notes.append(caps.run(ctx, k, call, "gl").get("note", "") if mode in ("auto", "notify") else why)
    return lead + "\n".join(n for n in notes if n)


def fix_in_thread(ctx, c) -> dict:
    """Возможность fix из треда MR: задание work, итог — ответом в этот тред."""
    from orchestrator.agents.inbox import act

    act.queue_work(
        ctx,
        f"gl:{_chat_key(c.item)}",
        [{"n": 1, "task": c.arg, "to": act.to_gl(c.mr["id"], c.item["id"])}],
        skey=c.skey,
        ticket=c.ticket,
        mr=c.mr,
    )
    return {"note": "взял правку — коммит пришлю ответом в этот тред"}


def check_fix(ctx, c) -> str:
    """Правка — только в моём MR (fail-closed: mine должен быть True)."""
    if c.mr is not None and c.mr.get("mine") is not True:
        return "правку в чужом MR не беру — это решает автор"
    return ""


@registry.agent("gitlab_chat.report")
def chat_report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"gitlab_chat готово: ответов={len(results)}")
    return {"handled": len(results), "details": results}


gitlab_chat = registry.pipeline(
    "gitlab_chat",
    [
        Produce(lambda ctx: None),
        chat_poll,
        Limit(lambda ctx: ctx.settings.get("gitlab_chat.max_per_run", 2)),
        ForEach(chat_one, on_error="collect"),
        chat_report,
    ],
)
