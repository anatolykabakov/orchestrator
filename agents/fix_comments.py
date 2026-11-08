"""fix_comments — разобрать ревью-комменты на СВОём MR через opencode (дизайн orchestra followup).

Триаж — ОДИН заземлённый ReAct-проход opencode с MCP (mr_diff/gitlab_file/gitlab_grep/mrs_for_ticket/
jira_search): модель сама ходит в репы/MR/Jira, проверяет факты и по каждому треду даёт вердикт.
Консервативно, как orchestra: авто-ответ в GitLab ТОЛЬКО на (а) fix — реально поправили код, и (б)
covered — замечание закрыто в другом месте, со ссылкой-доказательством. Всё спорное/сомнительное/про
вкус/дизайн/валидный-но-не-правим → handoff ЧЕЛОВЕКУ (в GitLab не пишем). Не спорим с ревьюером авто.
На fix — ОДИН кодер правит в базовом чекауте, verify(build) перед push; ответ fix честно перечисляет
незакрытое (deferred), без «поправил» на то, что не закрыто.

Задача=сессия: триаж и кодер — ходы ОДНОЙ сессии задачи (ledger opencode.session.<тикет>,
cwd=workspace ~/atom), той же, где задача планировалась и делалась (task) — ответ ревьюеру
опирается на реальные решения. Сессии нет (старые задачи) — холодный старт: ход восстановления
контекста (taskctx.open_task_session). Ручное подключение `opencode -s <id>`.

Дедуп: fc_seen (вердикт без ответа вынесен на этом состоянии треда — last_note_id), fc_handled
(журнал). GitLab — источник истины для отвечающих вердиктов: удалил ответ агента → last_author снова
ревьюер → тред снова в работе.
"""

from __future__ import annotations

import os
import re

from ..core import Filter, ForEach, Limit, Produce, registry
from ..core.errors import SkipItem
from ..services import build_ok, repo_lock
from .taskctx import (
    READER,
    TRIAGE,
    coder_turn,
    lockdir,
    mark_seen,
    open_task_session,
    parent_ticket,
    repo_dir,
    session_key,
    task_session,
    tools_note,
    tracedir,
    workspace,
)

MARKER = "<!-- orc:fix-comments -->"
COVERED, FIX, ACK, HANDOFF, IGNORE = "covered", "fix", "ack", "handoff", "ignore"

TRIAGE_PROMPT = """Ты — автор MR {mr} (тикет {ticket}), отвечаешь ревьюерам на СВОём MR. По КАЖДОМУ
треду реши, что делать. Это ОДИН проход: сперва проверь факты инструментами, потом выдай JSON.
Контекст задачи (что и почему ты делал) у тебя в этой сессии — не перечитывай дифф и файлы
целиком; инструменты — только чтобы проверить конкретный факт по треду.

Инструменты (read-only, MCP orcgitlab): mr_diff, mr_discussions (треды MR с ответами),
gitlab_file/gitlab_grep (любая репа по ref — adas/adas-spec, navigation и т.д.), mrs_for_ticket,
jira_search, jira_issue (тикет с комментами), ci_health. Сначала проверь САМ
(код/дифф/соседние MR/тикет) — не проси ревьюера «проверить» или «кинуть ссылку» на то, что видишь сам.

Категории:
- fix — конкретная правка ФАЙЛОВ В РЕПЕ этого MR (код, тесты, доки в репе), понятно ЧТО менять, и правка
  НЕ упирается в открытый вопрос (дизайн ещё обсуждается, ждём решения/релиза) → `task` кодеру.
  Описание MR, лейблы, Draft, ответы людям — это НЕ fix (кодер правит только файлы). Если замечание
  ШИРЕ правки (часть не закрывается — напр. поля нет в выпущенной спеке, зависит от другого MR) →
  остаток в `deferred` (уйдёт в ответ честно, без переобещания).
- covered — замечание уже закрыто В ДРУГОМ МЕСТЕ (этот/соседний MR, спека, существующий механизм), и ты
  можешь дать ССЫЛКУ-ДОКАЗАТЕЛЬСТВО (path:line / group/proj!iid / тикет). В `reply` — короткий ответ со
  ссылкой. Сюда же — замечание закрыто ЧАСТИЧНО существующим кодом: нейтрально покажи, что уже есть
  (точные строки, открытые инструментом в этом ходе), и честно назови, что остаётся.
- ack — ревьюер ПРАВ по существу, но правка сейчас не делается: упирается в открытый вопрос (дизайн ещё
  обсуждается, ждём решения/релиза/другого MR) или это не правка файлов (описание MR и т.п.). В `reply` —
  короткий ответ по существу: согласие с фактом (со ссылкой path:line, где это видно в коде), что именно
  блокирует (кто/что решает, ссылка на тред/тикет/MR) — БЕЗ обещаний от первого лица («поправлю»,
  «сделаю») и без сроков.
- handoff — нужен ЧЕЛОВЕК, в GitLab НЕ пишем: ты НЕ согласен с ревьюером или хочешь возразить; спор о
  вкусе/структуре/приоритетах; ЛИБО ты не уверен в фактах. В `why` — одна строка человеку, о чём речь.
- ignore — расплывчато / не к этому MR / информационное сообщение без запроса / ревьюер сам снял
  замечание.

ГЛАВНОЕ ПРАВИЛО (как в orchestra): НЕ спорь с ревьюером автоматически. covered — «вот где уже сделано»
со ссылкой, ack — «да, так и есть, вот что блокирует», а НЕ «ты неправ». Уточнить факт можно, только
процитировав строки кода, которые ты ОТКРЫЛ инструментом в этом ходе, и без оценочных слов («смотри»,
«на самом деле», «ошибаешься»). Нет строк, есть тень сомнения, или это вкус — handoff. Лучше отдать
человеку, чем уверенно ответить неверно. Вкус и структуру решает автор (человек).

ОПИСАНИЕ MR: если по треду надо поправить описание MR (оно расходится с кодом), напиши в поле `desc`
кратко ЧТО поправить. Описание правит оркестратор отдельно — в `reply` не пиши, что описание поправлено.

ЗАЗЕМЛЕНИЕ: ссылайся ТОЛЬКО на реально открытое инструментами (path:line, group/proj!iid подтверждён
через mrs_for_ticket/mr_diff, ID тикета из jira_search). Не выдумывай номера MR, не пиши «(merged)» без
проверки. В reply не обещай действий от первого лица — только факты.

ТРЕДЫ (реши по каждому, верни id дословно):
{threads}

Сначала изучи инструментами, ПОТОМ верни ПОСЛЕДНИМ сообщением СТРОГО JSON без markdown:
{{"items":[{{"id":"<id дословно>","verdict":"fix|covered|ack|handoff|ignore","confidence":"high|low","task":"<для fix: что менять>","deferred":"<для fix: что НЕ закрывается и почему, или пусто>","reply":"<для covered/ack: ответ по существу со ссылкой>","desc":"<что поправить в описании MR или пусто>","why":"<одна фраза>"}}]}}"""

CODER_FIX_COMMENTS = """Ты правишь ревью-комменты на MR в этом рабочем дереве (ветка MR вычекана).
Внеси ТОЧЕЧНЫЕ правки по каждому замечанию — минимально, без рефакторинга и постороннего.
У тебя read/grep/edit и MCP (mr_diff — что изменил MR; gitlab_file/gitlab_grep — код
зависимости в ПРАВИЛЬНОЙ версии по ref; ci_health). bash недоступен. НЕ угадывай имена/инклуды — найди поиском.
Замечание неверно/небезопасно без решения человека — пропусти его.

ГДЕ ПРАВИШЬ: cwd — общий каталог реп. Ветка MR вычекана в каталоге {repo_dir}/ — правь ТОЛЬКО
там, относительными путями от cwd (напр. `{repo_dir}/src/...`). НЕ правь по абсолютным путям и в
других каталогах — правки туда НЕ попадут в коммит. Код зависимостей (другие репы) — только
ЧИТАТЬ через gitlab_file/gitlab_grep, не редактировать. Контекст задачи у тебя есть — сразу к
правке, короткий поиск ок.

ЗАМЕЧАНИЯ:
{comments}

Внеси правки инструментами edit/write (НЕ коммить). В конце ответа — отчёт по КАЖДОМУ замечанию:
=== done ===
#1: <что именно изменил, в каких файлах> | или: не сделано — <почему>
#2: ...
Пиши «сделано» только про реально внесённые правки по ЭТОМУ замечанию."""


def _origin(mr, tid):
    return f"{mr['id']}#{tid}"


def _seen_key(mr, t):
    return f"{mr['id']}#{t['id']}#{t.get('last_note_id', '')}"


def _actionable(ctx, mr):
    """Треды, ждущие меня: открыт, последний коммент не мой, вердикт на этом состоянии не вынесен."""
    gl = ctx.services.gitlab
    me = getattr(gl, "me", lambda: "")()
    return [
        t
        for t in gl.unresolved_threads(mr["id"])
        if t.get("last_author") != me and not ctx.ledger.done("fc_seen", _seen_key(mr, t))
    ]


def _reply(gl, mr, tid, text):
    gl.reply_thread(mr["id"], tid, text + "\n" + MARKER)


def _mark(ctx, mr, items):
    for t, _ in items:
        ctx.ledger.mark("fc_seen", _seen_key(mr, t))
        ctx.ledger.mark("fc_handled", _origin(mr, t["id"]))


def _norm(data):
    """Нормализовать item триажа. Дефолт/сомнение → handoff (человеку), не covered — не спорим авто.
    Низкая уверенность в covered → handoff (не постим возможно-неверное опровержение)."""
    v = str(data.get("verdict", "")).lower()
    verdict = next((x for x in (COVERED, FIX, ACK, HANDOFF, IGNORE) if x in v), HANDOFF)
    if verdict in (COVERED, ACK) and str(data.get("confidence", "")).lower().startswith("low"):
        verdict = HANDOFF
    if verdict in (COVERED, ACK) and not str(data.get("reply", "")).strip():
        verdict = HANDOFF  # отвечающий вердикт без текста ответа — человеку
    return {
        "verdict": verdict,
        "task": str(data.get("task", "")),
        "deferred": str(data.get("deferred", "")),
        "reply": str(data.get("reply", "")),
        "desc": str(data.get("desc", "") or ""),
        "why": str(data.get("why", "")),
    }


def _triage(ctx, mr, threads):
    """ОДИН заземлённый проход триажа: ReAct-сессия opencode с MCP (mr_diff/gitlab_file/gitlab_grep/
    mrs_for_ticket/jira_search) — сама ходит в репы/MR/Jira, проверяет факты и возвращает по каждому
    треду вердикт + (для covered) готовый ответ со ссылкой. Один триаж на все треды (без доп. прогонов).
    Тред без вердикта → handoff (консервативно: к человеку, не спорим авто)."""
    rendered = "\n".join(
        f"- id: {t['id']}\n  место: {t.get('path', '?')}:{t.get('line', 0)} | автор: {t.get('author', 'ревьюер')}\n"
        f"  текст: {t['text']}\n"
        f"  раньше по треду: {ctx.ledger.get_state('fc_decision.' + _origin(mr, t['id']), '') or 'нет'}"
        for t in threads
    )
    ticket = parent_ticket(mr) or mr["id"]
    key = session_key(mr)
    # задача=сессия: тёплая — резюм + дельта; холодная — сперва ход восстановления контекста
    sid, prefix = open_task_session(ctx, key, parent_ticket(mr), mr, "triage-ctx")
    prompt = (
        tools_note(sid)
        + prefix
        + TRIAGE_PROMPT.format(mr=mr["id"], ticket=ticket, threads=rendered)
    )
    data, new = ctx.services.opencode.run_json(
        prompt,
        cwd=workspace(ctx),
        resume=sid,
        agent=TRIAGE,  # только MCP: ходит по API, не по ФС
        stream_path=os.path.join(tracedir(ctx), f"oc-triage-{ctx.run_id}.jsonl"),
    )
    sid = new or sid
    if sid:
        ctx.ledger.set_state(key, sid)
        ctx.services.opencode.dump_session(
            sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-triage-{ctx.run_id}.md")
        )
        ctx.ledger.audit("fix_comments.triage", mr["id"], "ok", sid, run_id=ctx.run_id)
    data = data or {}
    items = data.get("items") if isinstance(data, dict) else data
    by_id = {str(it.get("id")): _norm(it) for it in (items or []) if isinstance(it, dict)}
    return {
        t["id"]: by_id.get(
            str(t["id"]),
            {
                "verdict": HANDOFF,
                "task": "",
                "deferred": "",
                "reply": "",
                "why": "триаж не вернул вердикт",
            },
        )
        for t in threads
    }


def _do_fixes(ctx, mr, fixes):
    """fix: ход кодера в сессии задачи → verify → push → ответ в тредах."""
    if not fixes:
        return 0, False, 0, 0
    if ctx.dry_run:
        for t, d in fixes:
            ctx.log.info(f"[dry] починил бы {_origin(mr, t['id'])}: {d.get('task', '')[:80]}")
        return 0, False, 0, 0
    with repo_lock(lockdir(ctx), mr["project"]):
        return _do_fixes_locked(ctx, mr, fixes)


def _do_fixes_locked(ctx, mr, fixes):
    gl, git = ctx.services.gitlab, ctx.services.git
    branch = mr.get("branch", "")
    # Кодер — ход сессии задачи (cwd=workspace); правит в постоянном чекауте репы внутри workspace,
    # ensure_repo ставит его на ветку MR (чужие незакоммиченные правки не сносит). commit/push оттуда.
    wt = git.prepared_checkout(mr["project"], branch) if git else None
    if not wt:
        _mark(ctx, mr, fixes)
        ctx.ledger.audit("fix_comments.human", mr["id"], "ok", "нет чекаута", run_id=ctx.run_id)
        return 0, False, 0, len(fixes)
    comments = "\n\n".join(
        f"#{n} [{t.get('path', '')}:{t.get('line', 0)}] {t['text']}"
        + (f" Задача: {d['task']}" if d.get("task") and d["task"] != "->" else "")
        for n, (t, d) in enumerate(fixes, 1)
    )
    key = session_key(mr)  # та же сессия задачи, где только что был триаж
    final, sid = coder_turn(
        ctx,
        CODER_FIX_COMMENTS.format(comments=comments, repo_dir=repo_dir(ctx, wt.path)),
        key=key,
        sid=task_session(ctx, key),
        repo_path=wt.path,
        tag="fixcomments",
    )
    if sid:
        ctx.ledger.audit("fix_comments.opencode", mr["id"], "ok", sid, run_id=ctx.run_id)
    files = git.commit_all(wt, "fix: address review comments")
    if not files:
        ctx.log.info(f"{mr['id']}: кодер не дал правки — к человеку ({final[:120]})")
        _mark(ctx, mr, fixes)
        return 0, False, 0, len(fixes)
    if not build_ok(ctx.settings, mr["project"], wt.path, ctx.log, require=True):
        ctx.log.info(f"{mr['id']}: verify красный/не настроен — НЕ пушу, к человеку")
        _mark(ctx, mr, fixes)
        return 0, False, 0, len(fixes)

    pushed, sha = False, ""
    if ctx.acting("push branch", mr["id"]):
        if not git.push_with_lease(wt, branch):
            raise SkipItem(f"{mr['id']}: push не удался")
        pushed = True
        head = git.rev_parse(wt.path, "HEAD")
        mark_seen(ctx, session_key(mr), mr["id"], head)  # свой пуш — не «коммиты не от тебя»
        sha = head[:12]
    # reply В САМОМ КОНЦЕ, после push (как orchestra), идемпотентно: GitLab — истина, перечитываем
    # last_author; если на треде уже мой ответ (конкурентный раннер/повтор успел) — не дублируем.
    replied, human = 0, 0
    if pushed:
        me = getattr(gl, "me", lambda: "")()
        last = {t["id"]: t.get("last_author") for t in gl.unresolved_threads(mr["id"])}
        report = parse_done(final)
        for n, (t, d) in enumerate(fixes, 1):
            tid = t["id"]
            if last.get(tid) == me:
                continue
            # «Поправил» — только по отчёту кодера про ЭТО замечание; один fix без отчёта — файлы коммита
            what = report.get(n, "") if report else (", ".join(files) if len(fixes) == 1 else "")
            if not what or _not_done(what):
                ctx.log.info(
                    f"{_origin(mr, tid)}: кодер не подтвердил правку ({what[:80]}) — человеку"
                )
                ctx.ledger.audit(
                    "fix_comments.handoff",
                    mr["id"],
                    "ok",
                    f"fix не сделан: {what}"[:80],
                    run_id=ctx.run_id,
                )
                human += 1
                continue
            if ctx.acting("reply thread", _origin(mr, tid)):
                # честно: что поправили по этому замечанию + что осталось (deferred), без переобещания
                defr = d.get("deferred", "").strip()
                msg = f"Поправил в {sha}: {what.rstrip('.')}."
                if defr:
                    msg += f"\n\nОстаётся (не закрыто этим MR, к обсуждению): {defr}"
                _reply(gl, mr, tid, msg)
                replied += 1
                ctx.ledger.audit("fix_comments.fix", mr["id"], "ok", what[:80], run_id=ctx.run_id)
    return len(fixes) - human, pushed, replied, human


def parse_done(text: str) -> dict:
    """Отчёт кодера `=== done ===` → {номер замечания: что сделано / «не сделано — …»}."""
    m = re.search(r"===\s*done\s*===\s*(.+)", text or "", re.S)
    out = {}
    for ln in (m.group(1) if m else "").splitlines():
        mm = re.match(r"\s*[-*]?\s*#?(\d+)\s*[:.)]\s*(.+)", ln)
        if mm:
            out[int(mm.group(1))] = mm.group(2).strip()
    return out


def _not_done(what: str) -> bool:
    return bool(re.match(r"\s*(не\s+сделан|не\s+правил|пропущ|skip|not\s+done)", what, re.I))


DESC_TURN = """Описание MR {mr} расходится с кодом — по замечаниям ревьюеров его надо поправить:
{notes}

ТЕКУЩЕЕ ОПИСАНИЕ:
{body}

Верни ПОЛНОЕ исправленное описание: сохрани структуру и всё верное, поправь только то, что
расходится с кодом (не обещай будущих действий от первого лица). Ничего не правь в файлах.
Ответ — только блок:
=== description ===
<полный текст описания>
=== end ==="""


def _update_description(ctx, mr, notes: list[str]) -> bool:
    """Ход сессии задачи (orc-reader) → исправленное описание → PUT через API. True — обновлено."""
    gl = ctx.services.gitlab
    body = (mr.get("description") or "").strip()
    if not notes or not body or not hasattr(gl, "set_description"):
        return False
    key = session_key(mr)
    sid = task_session(ctx, key)
    final, new = ctx.services.opencode.run(
        tools_note(sid)
        + DESC_TURN.format(mr=mr["id"], notes="\n".join(f"- {n}" for n in notes), body=body),
        cwd=workspace(ctx),
        resume=sid,
        agent=READER,
        stream_path=os.path.join(tracedir(ctx), f"oc-desc-{ctx.run_id}.jsonl"),
    )
    if new:
        ctx.ledger.set_state(key, new)
    m = re.search(r"===\s*description\s*===\s*(.+?)\s*===\s*end\s*===", final or "", re.S)
    text = m.group(1).strip() if m else ""
    if len(text) < max(80, len(body) // 3):  # пусто/обрезано — не портим описание
        ctx.log.info(f"{mr['id']}: исправленное описание не получено — не трогаю")
        return False
    if not ctx.acting("update MR description", mr["id"]):
        return False
    gl.set_description(mr["id"], text)
    ctx.ledger.audit(
        "fix_comments.description", mr["id"], "ok", "; ".join(notes)[:80], run_id=ctx.run_id
    )
    return True


@registry.agent("fix_comments.select")
def select_my_mrs(ctx, _p):
    projects = ctx.settings.get("review.projects", [])
    return ctx.services.gitlab.open_mrs(projects or None)


@registry.agent("fix_comments.one_mr")
def fix_comments_one(ctx, mr):
    gl = ctx.services.gitlab
    threads = _actionable(ctx, mr)
    if not threads:
        raise SkipItem(f"{mr['id']}: нет тредов, ждущих меня")

    verdicts = _triage(ctx, mr, threads)  # дешёвый батч-триаж для ВЕРДИКТА (стиль orchestra)
    # свежий last_author (триаж шёл минуты): идемпотентность против гонки конкурентных раннеров —
    # если на треде уже мой ответ, не дублируем (как followup orchestra).
    me = getattr(gl, "me", lambda: "")()
    last = {t["id"]: t.get("last_author") for t in gl.unresolved_threads(mr["id"])}
    # описание MR — ДО ответов: ответ упоминает правку описания, только если она реально прошла
    desc_notes = [d["desc"].strip() for d in verdicts.values() if d.get("desc", "").strip()]
    desc_done = _update_description(ctx, mr, desc_notes) if desc_notes else False
    fixes, covered, acked, handoff_n, posted, human_inv = [], 0, 0, 0, 0, 0
    for t in threads:
        d = verdicts[t["id"]]
        ctx.log.info(f"решение {mr['id']} thread {t['id']}: {d['verdict']}")
        if not ctx.dry_run:  # dry не мутирует дедуп/recall (иначе засорит actionable)
            ctx.ledger.set_state(
                f"fc_decision.{_origin(mr, t['id'])}", f"{d['verdict']}: {d.get('why', '')}"[:200]
            )  # recall по треду
        if d["verdict"] in (
            COVERED,
            ACK,
        ):  # отвечающие: «вот где сделано» / «да, вот что блокирует»
            if last.get(t["id"]) == me:  # уже ответлено (гонка/повтор) — не дублируем
                if not ctx.dry_run:
                    ctx.ledger.mark("fc_handled", _origin(mr, t["id"]))
                continue
            reply = d.get("reply", "").strip()  # заземлённый ответ со ссылкой
            if reply and desc_done and d.get("desc", "").strip():
                reply += f"\n\nОписание MR поправлено: {d['desc'].strip().rstrip('.')}."
            if reply and ctx.acting("reply thread", _origin(mr, t["id"])):
                _reply(gl, mr, t["id"], reply)
                posted += 1
                if d["verdict"] == ACK:
                    acked += 1
                else:
                    covered += 1
                if not ctx.dry_run:
                    ctx.ledger.mark("fc_handled", _origin(mr, t["id"]))
                ctx.ledger.audit(
                    f"fix_comments.{d['verdict']}",
                    mr["id"],
                    "ok",
                    d.get("why", "")[:60],
                    run_id=ctx.run_id,
                )
            else:  # без текста ответа (пусто/dry) → человеку
                if not ctx.dry_run:
                    ctx.ledger.mark("fc_seen", _seen_key(mr, t))
                    ctx.ledger.mark("fc_handled", _origin(mr, t["id"]))
                human_inv += 1
        elif d["verdict"] == FIX:
            fixes.append((t, d))
        elif (
            d["verdict"] == HANDOFF
        ):  # нужен человек — в GitLab НЕ пишем (не спорим авто, дизайн orchestra)
            if not ctx.dry_run:
                ctx.ledger.mark("fc_seen", _seen_key(mr, t))
                ctx.ledger.mark("fc_handled", _origin(mr, t["id"]))
            ctx.ledger.audit(
                "fix_comments.handoff", mr["id"], "ok", d.get("why", "")[:80], run_id=ctx.run_id
            )
            handoff_n += 1
            human_inv += 1
        else:  # ignore → дроп, в GitLab не пишем
            if not ctx.dry_run:
                ctx.ledger.mark("fc_seen", _seen_key(mr, t))
                ctx.ledger.mark("fc_handled", _origin(mr, t["id"]))

    fixed, pushed, replied, human = _do_fixes(ctx, mr, fixes)
    human += human_inv
    ctx.log.info(
        f"fix {mr['id']}: covered={covered} ack={acked} fixed={fixed} handoff={handoff_n} "
        f"ответов={posted + replied} человеку={human}"
    )
    return {
        "mr": mr["id"],
        "covered": covered,
        "ack": acked,
        "fixed": fixed,
        "pushed": pushed,
        "replied": posted + replied,
        "handoff": handoff_n,
        "human": human,
    }


@registry.agent("fix_comments.report")
def report(ctx, results):
    results = [r for r in results if r]
    s = {
        k: sum(r.get(k, 0) for r in results)
        for k in ("covered", "ack", "fixed", "replied", "handoff", "human")
    }
    ctx.log.info(
        f"fix-comments готово: MR={len(results)} covered={s['covered']} "
        f"fixed={s['fixed']} handoff={s['handoff']} human={s['human']}"
    )
    return {"mrs": len(results), **s, "details": results}


fix_comments = registry.pipeline(
    "fix_comments",
    [
        Produce(lambda ctx: None),
        select_my_mrs,
        Filter(
            lambda m: m.get("mine") and any(not t.get("resolved") for t in m.get("threads", []))
        ),
        Limit(lambda ctx: ctx.settings.get("review.max_mrs_per_run", 3)),
        ForEach(fix_comments_one, on_error="collect"),
        report,
    ],
)
