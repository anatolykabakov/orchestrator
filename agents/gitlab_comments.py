"""gitlab_comments — ответить на ревью своего MR: триаж → фикс.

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
"""

from __future__ import annotations

import json
import os
import re
import time

from ..core import Filter, ForEach, Limit, Produce, registry
from ..core.errors import SkipItem
from ..services import repo_lock
from ..services.repo import discard, dry_patch, land_check, reset_submodules
from . import prompts
from .taskctx import (
    DEV,
    READER,
    engine,
    delta_note,
    lockdir,
    mark_seen,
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

MARKER = "<!-- orc:fix-comments -->"  # старая метка: только распознаётся (disclosure._LEGACY), не ставится
FIX, ANSWER, HUMAN, IGNORE = "fix", "answer", "human", "ignore"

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
        if not _answered(t, me) and not ctx.ledger.done("fc_seen", _seen_key(mr, t))
    ]


def _answered(t, me) -> bool:
    """Последнее слово в треде — моё (ассистента правок)? Реплики пользователя без подписи ИИ и ассистента
    ревью — ждут ответа, как реплики людей."""
    v = t.get("last_voice")
    return v == "ai:fix_comments" if v is not None else t.get("last_author") == me


def _reply(gl, mr, tid, text):
    return gl.reply_thread(mr["id"], tid, text, role="fix_comments")  # подпись и тег роли — mark()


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
    if re.match(r"(ничего|нет|не требуется|—|-|n/?a)(\W|$)", out["deferred"], re.I):
        out["deferred"] = ""  # «Ничего — правка закрывает…» — не остаток
    if (verdict == FIX and not out["task"]) or (verdict == ANSWER and not out["reply"]):
        verdict = HUMAN
    return {"verdict": verdict, **out}


def _turn(ctx, prompt, *, sid, agent, tag, eng):
    data, new = eng.run_json(
        prompt,
        cwd=workspace(ctx),
        resume=sid,
        agent=agent,
        stream_path=os.path.join(tracedir(ctx), f"oc-{tag}-{ctx.run_id}.jsonl"),
    )
    return (data if isinstance(data, dict) else {}), (new or sid)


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


def triage_turn(ctx, mr, threads, repo, sid, eng=None):
    """Ход 1: вердикт по каждому треду → ([norm по порядку тредов], sid)."""
    eng = eng or ctx.services.opencode
    ticket = parent_ticket(mr)
    rb = getattr(ctx.services, "runbooks", None)  # карта кода проекта — быстрее ориентироваться
    runbook, sent = prompts.runbooks_once(ctx, sid, [rb.item(mr["project"])] if rb else [])
    rules, sent2 = prompts.rules(ctx, sid, "gitlab_comments.triage_rules", "Правила триажа тредов")
    decisions, sent3 = prompts.decisions_once(ctx, sid, mr.get("resolved_log") or [],
                                              [t.get("path", "") for t in threads])
    prompt = prompts.render(
        "gitlab_comments.triage",
        context=delta_note(ctx, session_key(mr), mr) if sid else "",
        runbook=runbook,
        rules=rules,
        decisions=decisions,
        mr=mr["id"],
        ticket=f" (задача {ticket})" if ticket else "",
        branch=mr.get("branch", ""),
        repo=repo,
        resume=" " + prompts.text("session.tools_resume") if resumed(eng, sid) else "",
        title=mr.get("title", ""),
        description=_clean(mr.get("description", "")) or "(пусто)",
        threads=render_threads(threads),
    )
    data, sid = _turn(ctx, prompt, sid=sid, agent=READER, tag="triage", eng=eng)
    prompts.mark_sent(ctx, sid, sent + sent2 + sent3)
    by_n = {}
    for it in data.get("items") or []:
        try:
            by_n[int(str(it.get("n", "")).lstrip("#"))] = _norm(it)
        except ValueError:
            continue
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
    data, sid = _turn(ctx, prompts.render("gitlab_comments.fix", repo=repo, tasks=tasks, rules=rules),
                      sid=sid, agent=DEV, tag="fix", eng=eng)
    prompts.mark_sent(ctx, sid, sent)
    if not isinstance(data, dict) or not ("addressed" in data or "skipped" in data):
        return None, {}, sid  # ход кодера сорвался (таймаут, останов демона) — не «решать человеку»

    def pick(key, field):
        out = {}
        for it in data.get(key) or []:
            try:
                out[int(str(it.get("n", "")).lstrip("#"))] = str(it.get(field, "")).strip()
            except ValueError:
                continue
        return out

    return pick("addressed", "summary"), pick("skipped", "reason"), sid


def _update_description(ctx, mr, notes: list[str], sid: str, done: list[str] = (), eng=None) -> bool:
    """Ход той же сессии (orc-reader) → исправленное описание → PUT через API. True — обновлено.
    notes — что поправить по замечаниям; done — что правка этого хода изменила в коде."""
    gl = ctx.services.gitlab
    body = (mr.get("description") or "").strip()
    if not (notes or done) or not body or not hasattr(gl, "set_description"):
        return False
    lst = lambda xs: "\n".join(f"- {x}" for x in xs) or "- (нет)"  # noqa: E731
    final, _ = (eng or ctx.services.opencode).run(
        prompts.render("gitlab_comments.description", mr=mr["id"], notes=lst(notes), done=lst(done), body=body),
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
        "gitlab_comments.description", mr["id"], "ok", "; ".join([*notes, *done])[:80], run_id=ctx.run_id
    )
    return True


@registry.agent("gitlab_comments.select")
def select_my_mrs(ctx, _p):
    projects = ctx.settings.get("review.projects", [])
    return ctx.services.gitlab.open_mrs(projects or None)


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


@registry.agent("gitlab_comments.one_mr")
def gitlab_comments_one(ctx, mr):
    gl, git = ctx.services.gitlab, ctx.services.git
    threads = _actionable(ctx, mr)
    if not threads:
        raise SkipItem(f"{mr['id']}: нет тредов, ждущих меня")
    key = session_key(mr)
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
            verdicts, sid = triage_turn(ctx, mr, threads, repo, sid0, eng)
            _store_verdicts(ctx, mr, threads, verdicts)
        if wt and git.dirty(wt.path):  # триаж только читает: что-то изменил — не в коммит
            ctx.log.info(f"{mr['id']}: после триажа чекаут грязный — откатываю")
            discard(wt.path, "HEAD")
        for t, v in zip(threads, verdicts):
            ctx.log.info(f"триаж {_origin(mr, t['id'])}: {v['verdict']} {v['task'][:100]}")
        # не больше max_fixes_per_mr правок за ход кодера (как autofix orchestra): длинный список задач
        # qwen делает хуже, а лишние треды не теряются — следующий прогон возьмёт их (без ответа и дедупа)
        fix_ns = [n for n, v in enumerate(verdicts, 1) if v["verdict"] == FIX]
        postponed = set(fix_ns[int(ctx.settings.get("gitlab_comments.max_fixes_per_mr", 5)):])
        if postponed:
            ctx.log.info(f"{mr['id']}: правок {len(fix_ns)} — беру {len(fix_ns) - len(postponed)}, "
                         f"остальные {len(postponed)} в следующий прогон")
        to_fix = [dict(v, verdict="later") if n in postponed else v for n, v in enumerate(verdicts, 1)]
        if wt and any(v["verdict"] == FIX for v in to_fix):
            addressed, skipped, sid = fix_turn(ctx, mr, threads, to_fix, repo, sid, eng)
            if addressed is None:
                coder_failed, addressed = True, {}
                ctx.log.warn(f"{mr['id']}: кодер не ответил — треды на правку повторю в следующий прогон")
            for n, why in skipped.items():
                ctx.log.info(f"фикс #{n} пропущен: {why[:120]}")
        pushed, sha = _land(ctx, mr, wt, bool(addressed), _commit_msg(threads, addressed)) if wt else (False, "")
        if sid:
            if ctx.dry_run:  # сессию с откатанной правкой в ledger не пишем — только транскрипт
                eng.dump_session(
                    sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-fixcomments-{ctx.run_id}.md")
                )
                ctx.log.info(f"[dry] сессия {getattr(eng, 'name', 'opencode')} {sid}")
            else:
                save_session(ctx, key, sid, "fixcomments", eng)
            ctx.ledger.audit("gitlab_comments.session", mr["id"], "ok", sid, run_id=ctx.run_id)
    # описание — до ответов: ответ упоминает правку описания, только если она реально прошла
    landed = pushed or (ctx.dry_run and bool(sha))  # правка реально в ветке (dry — зелёная)
    # описание правим только по тому, что реально в ветке: desc у fix — когда правка легла
    # (иначе описание расходится с кодом), у answer/прочих — как есть
    notes = [
        v["desc"] for n, v in enumerate(verdicts, 1)
        if v["desc"] and n not in postponed and (v["verdict"] != FIX or (landed and n in addressed))
    ]
    done = [addressed[n] for n in sorted(addressed)] if landed else []
    desc_done = _update_description(ctx, mr, notes, sid, done, eng) if (notes or done) and sid else False

    me = getattr(gl, "me", lambda: "")()
    last = {t["id"]: _answered(t, me) for t in gl.unresolved_threads(mr["id"])}
    n_fix = n_ans = n_human = n_skip = posted = 0
    links = {FIX: [], ANSWER: []}  # id нот ответов — одна строка уведомления на MR со ссылками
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
        ctx.log.info(f"итог {_origin(mr, t['id'])}: {verdict}")
        if verdict in (FIX, ANSWER):
            if v["desc"]:
                reply = _drop_desc_mentions(reply)
            if desc_done and v["desc"]:
                reply += "\n\nОписание MR поправлено."  # desc — задание ходу описания, не текст
            if last.get(t["id"]):  # уже ответили (гонка/повтор) — не дублируем
                _mark(ctx, mr, t)
                continue
            if ctx.dry_run:
                ctx.log.info(f"[dry] ответ {_origin(mr, t['id'])}:\n{reply}")
            if ctx.acting("reply thread", _origin(mr, t["id"])):
                nid = _reply(gl, mr, t["id"], reply)
                posted += 1
                links[verdict].append(nid or t.get("last_note_id", ""))
                ctx.ledger.audit(f"gitlab_comments.{verdict}", mr["id"], "ok", reply[:80], run_id=ctx.run_id)
            n_fix += verdict == FIX
            n_ans += verdict == ANSWER
        elif verdict == HUMAN:  # в GitLab не пишем
            ctx.ledger.audit("gitlab_comments.human", mr["id"], "ok", t["id"][:8], run_id=ctx.run_id)
            why = skipped.get(n) or (v["task"] and f"правка не легла: {v['task']}") or v["reply"] or "триаж: решать тебе"
            ctx.report(mr, f"❗ к тебе: {_thread_link(mr, t)} — {_short(why, 100)}",
                       once=f"fc:{_origin(mr, t['id'])}:{t.get('last_note_id', '')}")
            n_human += 1
        else:
            n_skip += 1
        _mark(ctx, mr, t)
    parts = []
    if links[FIX]:
        parts.append(ctx.links(mr, links[FIX], "поправил", f" в {sha[:8]}"))
    if links[ANSWER]:
        parts.append(ctx.links(mr, links[ANSWER], "ответил"))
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


def _commit_msg(threads, addressed) -> str:
    """Сообщение коммита правок: заголовок + по строке на тред (где, кто — что сделано)."""
    lines = [f"- {_who(threads[n - 1])}: {_short(addressed[n], 100)}"
             for n in sorted(addressed) if 0 < n <= len(threads)]
    head = f"fix: review comments ({len(lines)})" if lines else "fix: address review comments"
    return head + ("\n\n" + "\n".join(lines) if lines else "")


def _land(ctx, mr, wt, want_fix, message="fix: address review comments"):
    """Правка модели в чекауте → сборка → коммит+push (live) | патч в traces и откат (dry).
    → (pushed, sha). dry: sha='<sha>' при непустой зелёной правке — для показа ответов."""
    git = ctx.services.git
    if not git.dirty(wt.path):
        if want_fix:
            ctx.log.info(f"{mr['id']}: кодер отчитался о правке, но файлы не изменены — к человеку")
        return False, ""
    if not want_fix:  # правил, но ничего не addressed — не пушим непрошеное
        ctx.log.info(f"{mr['id']}: правки без addressed — откатываю")
        discard(wt.path, "HEAD")
        return False, ""
    why = land_check(ctx.settings, mr["project"], wt.path, ctx.log)
    if why.startswith("кодер правил lock"):
        ctx.log.info(f"{mr['id']}: {why}, к человеку")
        return False, ""
    if ctx.dry_run:
        dest = os.path.join(tracedir(ctx), f"oc-fixdiff-{ctx.run_id}.patch")
        dry_patch(wt.path, dest)
        ctx.log.info(f"[dry] правка → {dest}; сборка {'КРАСНАЯ' if why else 'зелёная'}; откатил")
        return False, ("" if why else "<sha>")
    if why:
        ctx.log.info(f"{mr['id']}: {why} — НЕ пушу, откатываю, к человеку")
        discard(wt.path, "HEAD")
        return False, ""
    git.commit_all(wt, message)
    if not ctx.acting("push branch", mr["id"]):
        return False, ""
    if not git.push_with_lease(wt, mr.get("branch", "")):
        raise SkipItem(f"{mr['id']}: push не удался")
    head = git.rev_parse(wt.path, "HEAD")
    mark_seen(ctx, session_key(mr), mr["id"], head)  # свой пуш — не «коммиты не от тебя»
    return True, head[:12]


@registry.agent("gitlab_comments.report")
def report(ctx, results):
    results = [r for r in results if r]
    s = {
        k: sum(r.get(k, 0) for r in results)
        for k in ("fixed", "answered", "human", "skipped", "replied")
    }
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
        Filter(
            lambda m: m.get("mine") and any(not t.get("resolved") for t in m.get("threads", []))
        ),
        Limit(lambda ctx: ctx.settings.get("review.max_mrs_per_run", 3)),
        ForEach(gitlab_comments_one, on_error="collect"),
        report,
    ],
)
