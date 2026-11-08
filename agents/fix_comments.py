"""fix_comments — ответить на ревью своего MR, схема orchestra (autofix): триаж → фикс.

Два хода ОДНОЙ сессии задачи (ledger opencode.session.<тикет>), коротких промптов:
1. ТРИАЖ (orc-reader: read/grep/glob + git на чтение + MCP, без правок) — по каждому треду
   fix | answer | human | ignore; для fix — точная задача, для answer — ответ по существу.
2. ФИКС (orc-dev: то же + edit) — только задачи fix, минимально; неверное/небезопасное без
   решения по дизайну — пропустить. Отчёт: addressed / skipped.

Страховка — в оркестраторе (как orchestra): ветка MR вычекана до триажа; сборка — без зелёной нет
пуша; push с lease; «Поправил в <sha>: …» только по addressed и только при непустом диффе;
human — в GitLab молчим. Описание MR — коротким ходом той же сессии, PUT API.
dry (--dry-live): ходы и сборка идут, патч → traces, чекаут откатывается; ответы и описание —
в лог/traces, наружу ничего, сессия в ledger не пишется.
Дедуп: fc_seen (вердикт на этом состоянии треда — last_note_id), fc_handled (журнал).
"""

from __future__ import annotations

import os
import re

from ..core import Filter, ForEach, Limit, Produce, registry
from ..core.errors import SkipItem
from ..services import build_ok, repo_lock
from ..services.runbooks import coder_preamble
from .taskctx import (
    DEV,
    READER,
    TOOLS_RESUME,
    delta_note,
    lockdir,
    mark_seen,
    parent_ticket,
    repo_dir,
    repo_dir_for,
    save_session,
    session_key,
    task_session,
    tracedir,
    workspace,
)

MARKER = "<!-- orc:fix-comments -->"
FIX, ANSWER, HUMAN, IGNORE = "fix", "answer", "human", "ignore"

TRIAGE_TURN = """Ты автор MR {mr}{ticket}. Ветка MR {branch} вычекана в {repo}/ — код читай там (read/grep,
git log/diff/show). Соседние репы и MR — gitlab_file (файл целиком по ref), gitlab_grep, gitlab_tree,
mr_diff, mr_info; тикет — jira_issue (MCP orcgitlab).{resume} Ничего не правь.

Описание MR ({title}):
{description}

По каждому треду реши:
- fix — понятно, ЧТО поменять в файлах репы. Открытый общий дизайн — не повод отказаться: если
  ревьюер сам предложил вариант без новых решений или вариант задан контрактом (спека, тикет,
  соседний MR) — это fix. deferred — только то, что эта правка НЕ закрывает; не повторяй там
  общий дизайн-вопрос, если правка его уже решает.
- answer — правка в файлах не нужна или невозможна: уже сделано существующим кодом (покажи
  path:line), упирается в релиз/другой MR, или это не файлы (описание MR, Draft). Короткий ответ по
  существу со ссылками path:line, без обещаний. Описание MR правит оркестратор по полю desc — в
  reply о нём не пиши.
- human — не согласен, спор о вкусе, не уверен в фактах.
- ignore — информационное сообщение без вопроса и просьбы (решение, статус, «замечания в силе»),
  не к этому MR. Подтверждать «принято» не нужно.
Читай сколько нужно: файлы целиком, вызывающих, соседние модули и репы — логика бывает связана.
Прежде чем утверждать «X нет», прочитай функцию целиком.

Треды:
{threads}

В конце — строго JSON:
{{"items": [{{"n": 1, "verdict": "fix|answer|human|ignore", "task": "для fix: что изменить",
"deferred": "для fix: что не закрыто", "reply": "для answer", "desc": "что поправить в описании MR"}}]}}"""

FIX_TURN = """Внеси правки в {repo}/ (ветка MR) по задачам ниже — минимально, код — с тестом, без рефакторинга
и постороннего. Поменял поведение — синхронизируй доки и реестр требований в репе, которые его
описывают. Не коммить и не собирай: сборку и тесты запускает оркестратор после хода. Задача неверна
или небезопасна без решения по дизайну — пропусти и скажи почему.

{tasks}

В конце — строго JSON:
{{"addressed": [{{"n": 1, "summary": "что сделал"}}], "skipped": [{{"n": 2, "reason": "почему"}}]}}"""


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


def _mark(ctx, mr, t):
    if not ctx.dry_run:  # dry не мутирует дедуп (иначе засорит actionable)
        ctx.ledger.mark("fc_seen", _seen_key(mr, t))
        ctx.ledger.mark("fc_handled", _origin(mr, t["id"]))


def _clean(text: str) -> str:
    return re.sub(r"\s*<!--.*?-->", "", text or "", flags=re.S).strip()  # служебные маркеры ботов


def render_threads(threads) -> str:
    out = []
    for n, t in enumerate(threads, 1):
        where = f"{t['path']}:{t.get('line', 0)}" if t.get("path") else "общий"
        out.append(f"#{n} [{where}] {t.get('author', 'ревьюер')}: {_clean(t['text'])}")
        out += [f"   ↳ {r['author']}: {_clean(r['text'])}" for r in t.get("replies", [])]
    return "\n".join(out)


def _drop_desc_mentions(reply: str) -> str:
    """Фразы модели про описание MR («Описание привожу в соответствие») — вон: о правке описания
    пишет оркестратор, и только если она прошла."""
    parts = re.split(r"(?<=[.!?])\s+", reply.strip())
    return " ".join(x for x in parts if not re.search(r"описани[еяю]", x, re.I)).strip()


def _norm(item: dict) -> dict:
    """Пункт триажа → {verdict, task, deferred, reply, desc}. Мусор/без текста → human."""
    v = str(item.get("verdict", "")).lower()
    verdict = next((x for x in (FIX, ANSWER, HUMAN, IGNORE) if x in v), HUMAN)
    out = {k: str(item.get(k, "") or "").strip() for k in ("task", "deferred", "reply", "desc")}
    if (verdict == FIX and not out["task"]) or (verdict == ANSWER and not out["reply"]):
        verdict = HUMAN
    return {"verdict": verdict, **out}


def _turn(ctx, prompt, *, sid, agent, tag):
    data, new = ctx.services.opencode.run_json(
        prompt,
        cwd=workspace(ctx),
        resume=sid,
        agent=agent,
        stream_path=os.path.join(tracedir(ctx), f"oc-{tag}-{ctx.run_id}.jsonl"),
    )
    return (data if isinstance(data, dict) else {}), (new or sid)


def triage_turn(ctx, mr, threads, repo, sid):
    """Ход 1: вердикт по каждому треду → ([norm по порядку тредов], sid)."""
    ticket = parent_ticket(mr)
    rb = getattr(ctx.services, "runbooks", None)  # карта кода проекта — быстрее ориентироваться
    prompt = (
        (delta_note(ctx, session_key(mr), mr) if sid else "")
        + (coder_preamble(rb.get(mr["project"])) if rb else "")
    ) + TRIAGE_TURN.format(
        mr=mr["id"],
        ticket=f" (задача {ticket})" if ticket else "",
        branch=mr.get("branch", ""),
        repo=repo,
        resume=" " + TOOLS_RESUME if sid else "",
        title=mr.get("title", ""),
        description=_clean(mr.get("description", "")) or "(пусто)",
        threads=render_threads(threads),
    )
    data, sid = _turn(ctx, prompt, sid=sid, agent=READER, tag="triage")
    by_n = {}
    for it in data.get("items") or []:
        try:
            by_n[int(str(it.get("n", "")).lstrip("#"))] = _norm(it)
        except ValueError:
            continue
    empty = {"verdict": HUMAN, "task": "", "deferred": "", "reply": "", "desc": ""}
    return [by_n.get(n, empty) for n in range(1, len(threads) + 1)], sid


def fix_turn(ctx, mr, threads, verdicts, repo, sid):
    """Ход 2 (та же сессия): правки по fix → ({n: summary} addressed, {n: reason} skipped, sid)."""
    tasks = "\n".join(
        f"#{n} [{t['path']}:{t.get('line', 0)}] {v['task']}" if t.get("path") else f"#{n} {v['task']}"
        for n, (t, v) in enumerate(zip(threads, verdicts), 1)
        if v["verdict"] == FIX
    )
    data, sid = _turn(ctx, FIX_TURN.format(repo=repo, tasks=tasks), sid=sid, agent=DEV, tag="fix")

    def pick(key, field):
        out = {}
        for it in data.get(key) or []:
            try:
                out[int(str(it.get("n", "")).lstrip("#"))] = str(it.get(field, "")).strip()
            except ValueError:
                continue
        return out

    return pick("addressed", "summary"), pick("skipped", "reason"), sid


DESC_TURN = """Описание MR {mr} надо привести к коду.
По замечаниям ревьюеров:
{notes}
В этом ходе в код внесено:
{done}

ТЕКУЩЕЕ ОПИСАНИЕ:
{body}

Верни ПОЛНОЕ исправленное описание: сохрани структуру и всё верное, поправь только то, что
расходится с кодом (не обещай будущих действий от первого лица). Ничего не правь в файлах.
Ответ — только блок:
=== description ===
<полный текст описания>
=== end ==="""


def _update_description(ctx, mr, notes: list[str], sid: str, done: list[str] = ()) -> bool:
    """Ход той же сессии (orc-reader) → исправленное описание → PUT через API. True — обновлено.
    notes — что поправить по замечаниям; done — что правка этого хода изменила в коде."""
    gl = ctx.services.gitlab
    body = (mr.get("description") or "").strip()
    if not (notes or done) or not body or not hasattr(gl, "set_description"):
        return False
    lst = lambda xs: "\n".join(f"- {x}" for x in xs) or "- (нет)"  # noqa: E731
    final, _ = ctx.services.opencode.run(
        DESC_TURN.format(mr=mr["id"], notes=lst(notes), done=lst(done), body=body),
        cwd=workspace(ctx),
        resume=sid,
        agent=READER,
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
    if not ctx.acting("update MR description", mr["id"]):
        return False
    gl.set_description(mr["id"], text)
    ctx.ledger.audit(
        "fix_comments.description", mr["id"], "ok", "; ".join([*notes, *done])[:80], run_id=ctx.run_id
    )
    return True


@registry.agent("fix_comments.select")
def select_my_mrs(ctx, _p):
    projects = ctx.settings.get("review.projects", [])
    return ctx.services.gitlab.open_mrs(projects or None)


@registry.agent("fix_comments.one_mr")
def fix_comments_one(ctx, mr):
    gl, git = ctx.services.gitlab, ctx.services.git
    threads = _actionable(ctx, mr)
    if not threads:
        raise SkipItem(f"{mr['id']}: нет тредов, ждущих меня")
    key = session_key(mr)
    addressed, skipped = {}, {}
    with repo_lock(lockdir(ctx), mr["project"]):
        # ветка MR — в постоянном чекауте внутри workspace ДО триажа: модель читает код там
        wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
        repo = repo_dir(ctx, wt.path) if wt else repo_dir_for(ctx, mr["project"])
        verdicts, sid = triage_turn(ctx, mr, threads, repo, task_session(ctx, key))
        if wt and git.dirty(wt.path):  # триаж только читает: что-то изменил — не в коммит
            ctx.log.info(f"{mr['id']}: после триажа чекаут грязный — откатываю")
            git._git(wt.path, "add", "-A")
            git._git(wt.path, "reset", "-q", "--hard", "HEAD")
        for t, v in zip(threads, verdicts):
            ctx.log.info(f"триаж {_origin(mr, t['id'])}: {v['verdict']} {v['task'][:100]}")
        if wt and any(v["verdict"] == FIX for v in verdicts):
            addressed, skipped, sid = fix_turn(ctx, mr, threads, verdicts, repo, sid)
            for n, why in skipped.items():
                ctx.log.info(f"фикс #{n} пропущен: {why[:120]}")
        pushed, sha = _land(ctx, mr, wt, bool(addressed)) if wt else (False, "")
        if sid:
            if ctx.dry_run:  # сессию с откатанной правкой в ledger не пишем — только транскрипт
                ctx.services.opencode.dump_session(
                    sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-fixcomments-{ctx.run_id}.md")
                )
                ctx.log.info(f"[dry] сессия {sid} (opencode -s {sid})")
            else:
                save_session(ctx, key, sid, "fixcomments")
            ctx.ledger.audit("fix_comments.session", mr["id"], "ok", sid, run_id=ctx.run_id)
    # описание — до ответов: ответ упоминает правку описания, только если она реально прошла
    notes = [v["desc"] for v in verdicts if v["desc"]]
    landed = pushed or (ctx.dry_run and bool(sha))  # правка реально в ветке (dry — зелёная)
    done = [addressed[n] for n in sorted(addressed)] if landed else []
    desc_done = _update_description(ctx, mr, notes, sid, done) if (notes or done) and sid else False

    me = getattr(gl, "me", lambda: "")()
    last = {t["id"]: t.get("last_author") for t in gl.unresolved_threads(mr["id"])}
    n_fix = n_ans = n_human = n_skip = posted = 0
    for n, (t, v) in enumerate(zip(threads, verdicts), 1):
        verdict, reply = v["verdict"], v["reply"]
        if verdict == FIX:
            if n in addressed and (pushed or (ctx.dry_run and sha)):
                reply = f"Поправил в {sha}: {addressed[n].rstrip('.')}."
                if v["deferred"]:
                    reply += f"\n\nОстаётся (не закрыто этим MR, к обсуждению): {v['deferred']}"
            else:  # кодер пропустил / правки нет / сборка красная — человеку
                verdict = HUMAN
        ctx.log.info(f"итог {_origin(mr, t['id'])}: {verdict}")
        if verdict in (FIX, ANSWER):
            if v["desc"]:
                reply = _drop_desc_mentions(reply)
            if desc_done and v["desc"]:
                reply += f"\n\nОписание MR поправлено: {v['desc'].rstrip('.')}."
            if last.get(t["id"]) == me:  # уже ответили (гонка/повтор) — не дублируем
                _mark(ctx, mr, t)
                continue
            if ctx.dry_run:
                ctx.log.info(f"[dry] ответ {_origin(mr, t['id'])}:\n{reply}")
            if ctx.acting("reply thread", _origin(mr, t["id"])):
                _reply(gl, mr, t["id"], reply)
                posted += 1
                ctx.ledger.audit(f"fix_comments.{verdict}", mr["id"], "ok", reply[:80], run_id=ctx.run_id)
            n_fix += verdict == FIX
            n_ans += verdict == ANSWER
        elif verdict == HUMAN:  # в GitLab не пишем
            ctx.ledger.audit("fix_comments.human", mr["id"], "ok", t["id"][:8], run_id=ctx.run_id)
            n_human += 1
        else:
            n_skip += 1
        _mark(ctx, mr, t)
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


def _land(ctx, mr, wt, want_fix):
    """Правка модели в чекауте → сборка → коммит+push (live) | патч в traces и откат (dry).
    → (pushed, sha). dry: sha='<sha>' при непустой зелёной правке — для показа ответов."""
    git = ctx.services.git
    if not git.dirty(wt.path):
        if want_fix:
            ctx.log.info(f"{mr['id']}: кодер отчитался о правке, но файлы не изменены — к человеку")
        return False, ""
    if not want_fix:  # правил, но ничего не addressed — не пушим непрошеное
        ctx.log.info(f"{mr['id']}: правки без addressed — откатываю")
        git._git(wt.path, "add", "-A")
        git._git(wt.path, "reset", "-q", "--hard", "HEAD")
        return False, ""
    green = build_ok(ctx.settings, mr["project"], wt.path, ctx.log, require=True)
    if ctx.dry_run:
        git._git(wt.path, "add", "-A")
        patch = git._git(wt.path, "diff", "--cached").stdout
        dest = os.path.join(tracedir(ctx), f"oc-fixdiff-{ctx.run_id}.patch")
        with open(dest, "w", encoding="utf-8") as f:
            f.write(patch)
        git._git(wt.path, "reset", "-q", "--hard", "HEAD")  # снимает и новые (staged) файлы
        ctx.log.info(f"[dry] правка → {dest}; сборка {'зелёная' if green else 'КРАСНАЯ'}; откатил")
        return False, ("<sha>" if green else "")
    if not green:
        ctx.log.info(f"{mr['id']}: сборка красная/не настроена — НЕ пушу, откатываю, к человеку")
        git._git(wt.path, "add", "-A")
        git._git(wt.path, "reset", "-q", "--hard", "HEAD")
        return False, ""
    git.commit_all(wt, "fix: address review comments")
    if not ctx.acting("push branch", mr["id"]):
        return False, ""
    if not git.push_with_lease(wt, mr.get("branch", "")):
        raise SkipItem(f"{mr['id']}: push не удался")
    head = git.rev_parse(wt.path, "HEAD")
    mark_seen(ctx, session_key(mr), mr["id"], head)  # свой пуш — не «коммиты не от тебя»
    return True, head[:12]


@registry.agent("fix_comments.report")
def report(ctx, results):
    results = [r for r in results if r]
    s = {
        k: sum(r.get(k, 0) for r in results)
        for k in ("fixed", "answered", "human", "skipped", "replied")
    }
    ctx.log.info(
        f"fix-comments готово: MR={len(results)} правка={s['fixed']} ответ={s['answered']} "
        f"человеку={s['human']} пропуск={s['skipped']}"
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
