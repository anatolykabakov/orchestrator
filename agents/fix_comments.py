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

from ..core import Filter, ForEach, Limit, Produce, registry
from ..core.errors import SkipItem
from ..services import build_ok, repo_lock
from .taskctx import (
    TRIAGE,
    coder_turn,
    lockdir,
    mark_seen,
    open_task_session,
    parent_ticket,
    repo_dir,
    session_key,
    task_session,
    tracedir,
    workspace,
)

MARKER = "<!-- orc:fix-comments -->"
COVERED, FIX, HANDOFF, IGNORE = "covered", "fix", "handoff", "ignore"

TRIAGE_PROMPT = """Ты — автор MR {mr} (тикет {ticket}), отвечаешь ревьюерам на СВОём MR. По КАЖДОМУ
треду реши, что делать. Это ОДИН проход: сперва проверь факты инструментами, потом выдай JSON.
Контекст задачи (что и почему ты делал) у тебя в этой сессии — не перечитывай дифф и файлы
целиком; инструменты — только чтобы проверить конкретный факт по треду.

Инструменты (read-only, MCP orcgitlab): mr_diff, mr_discussions (треды MR с ответами),
gitlab_file/gitlab_grep (любая репа по ref — adas/adas-spec, navigation и т.д.), mrs_for_ticket,
jira_search, jira_issue (тикет с комментами), ci_health. Сначала проверь САМ
(код/дифф/соседние MR/тикет) — не проси ревьюера «проверить» или «кинуть ссылку» на то, что видишь сам.

Категории:
- fix — конкретная правка в коде, понятно ЧТО менять → `task` кодеру. Если замечание ШИРЕ правки
  (часть не закрывается — напр. нужного поля нет в выпущенной спеке, зависит от другого MR) →
  перечисли остаток в `deferred` (уйдёт в ответ честно, без переобещания).
- covered — замечание уже закрыто В ДРУГОМ МЕСТЕ (этот/соседний MR, спека, уже существующий механизм),
  и ты можешь дать ССЫЛКУ-ДОКАЗАТЕЛЬСТВО (path:line / group/proj!iid / тикет). В `reply` — короткий
  заземлённый ответ со ссылкой.
- handoff — нужен ЧЕЛОВЕК, в GitLab НЕ пишем: несогласие с ревьюером; спор о дизайне/вкусе/приоритетах/
  планах; замечание — валидный дефект, который сейчас не правим; ЛИБО ты не до конца уверен. В `why` —
  одна строка человеку, о чём речь.
- ignore — расплывчато / не к этому MR / ревьюер сам снял замечание в треде.

ГЛАВНОЕ ПРАВИЛО (как в orchestra): НЕ спорь с ревьюером автоматически. covered — это «вот где уже
сделано» со ссылкой, а НЕ «ты неправ про поведение кода». Если твой ответ сводится к доказательству,
что трактовка ревьюера неверна, ИЛИ есть хоть тень сомнения, ИЛИ это вкус/дизайн — ставь handoff, НЕ
covered. Лучше отдать человеку, чем уверенно ответить неверно. Вкус и структуру решает автор (человек).

ЗАЗЕМЛЕНИЕ: ссылайся ТОЛЬКО на реально открытое инструментами (path:line, group/proj!iid подтверждён
через mrs_for_ticket/mr_diff, ID тикета из jira_search). Не выдумывай номера MR, не пиши «(merged)» без
проверки. В reply не обещай действий от первого лица — только факты.

ТРЕДЫ (реши по каждому, верни id дословно):
{threads}

Сначала изучи инструментами, ПОТОМ верни ПОСЛЕДНИМ сообщением СТРОГО JSON без markdown:
{{"items":[{{"id":"<id дословно>","verdict":"fix|covered|handoff|ignore","confidence":"high|low","task":"<для fix: что менять>","deferred":"<для fix: что НЕ закрывается и почему, или пусто>","reply":"<для covered: ответ со ссылкой>","why":"<одна фраза>"}}]}}"""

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

Внеси правки инструментами edit/write и остановись (НЕ коммить)."""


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
    verdict = next((x for x in (COVERED, FIX, HANDOFF, IGNORE) if x in v), HANDOFF)
    if verdict == COVERED and str(data.get("confidence", "")).lower().startswith("low"):
        verdict = HANDOFF
    return {
        "verdict": verdict,
        "task": str(data.get("task", "")),
        "deferred": str(data.get("deferred", "")),
        "reply": str(data.get("reply", "")),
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
    prompt = prefix + TRIAGE_PROMPT.format(mr=mr["id"], ticket=ticket, threads=rendered)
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
    replied = 0
    if pushed:
        me = getattr(gl, "me", lambda: "")()
        last = {t["id"]: t.get("last_author") for t in gl.unresolved_threads(mr["id"])}
        for t, d in fixes:
            tid = t["id"]
            if last.get(tid) == me:
                continue
            if ctx.acting("reply thread", _origin(mr, tid)):
                # честно: что поправили + что осталось незакрытым (deferred), без переобещания
                defr = d.get("deferred", "").strip()
                msg = f"Поправил в {sha}: {', '.join(files)}."
                if defr:
                    msg += f"\n\nОстаётся (не закрыто этим MR, к обсуждению): {defr}"
                _reply(gl, mr, tid, msg)
                replied += 1
                ctx.ledger.audit(
                    "fix_comments.fix", mr["id"], "ok", ", ".join(files)[:80], run_id=ctx.run_id
                )
    return len(fixes), pushed, replied, 0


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
    fixes, covered, handoff_n, posted, human_inv = [], 0, 0, 0, 0
    for t in threads:
        d = verdicts[t["id"]]
        ctx.log.info(f"решение {mr['id']} thread {t['id']}: {d['verdict']}")
        if not ctx.dry_run:  # dry не мутирует дедуп/recall (иначе засорит actionable)
            ctx.ledger.set_state(
                f"fc_decision.{_origin(mr, t['id'])}", f"{d['verdict']}: {d.get('why', '')}"[:200]
            )  # recall по треду
        if d["verdict"] == COVERED:
            if last.get(t["id"]) == me:  # уже ответлено (гонка/повтор) — не дублируем
                if not ctx.dry_run:
                    ctx.ledger.mark("fc_handled", _origin(mr, t["id"]))
                continue
            reply = d.get("reply", "").strip()  # заземлённый ответ «вот где сделано» со ссылкой
            if reply and ctx.acting("reply thread", _origin(mr, t["id"])):
                _reply(gl, mr, t["id"], reply)
                posted += 1
                covered += 1
                if not ctx.dry_run:
                    ctx.ledger.mark("fc_handled", _origin(mr, t["id"]))
                ctx.ledger.audit(
                    "fix_comments.covered", mr["id"], "ok", d.get("why", "")[:60], run_id=ctx.run_id
                )
            else:  # covered без текста ответа (пусто/dry) → человеку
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
        f"fix {mr['id']}: covered={covered} fixed={fixed} handoff={handoff_n} "
        f"ответов={posted + replied} человеку={human}"
    )
    return {
        "mr": mr["id"],
        "covered": covered,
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
        for k in ("covered", "fixed", "replied", "handoff", "human")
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
