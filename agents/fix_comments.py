"""fix_comments — разобрать ревью-комменты на СВОём MR В КОНТЕКСТЕ ЗАДАЧИ.

Модель сама разбирается в коде инструментами (read-only ReAct), опираясь на бриф задачи
(тикет + соседние MR + рунбук + прошлые шаги сессии), решает covered/fix/discuss/ignore,
правит в worktree, verify (build+tests) обязателен перед push. Задача = сессия: узловые
решения персистятся по тикету (ключ=тред) и подмешиваются в следующий ран.
"""
from __future__ import annotations

import re

from ..core import ForEach, Filter, Limit, Produce, registry
from ..core.errors import SkipItem
from ..services import (Tool, build_analysis_tools, build_api_analysis_tools, build_ok,
                        ensure_repo, git_authurl, push_branch, rebase_onto, run_analysis)
from . import prompts
from .taskctx import parent_ticket, session

MARKER = "<!-- orc:fix-comments -->"
COVERED, FIX, DISCUSS, IGNORE = "covered", "fix", "discuss", "ignore"


def _field(text: str, name: str) -> str:
    m = re.search(rf"^{name}:\s*(.*)$", text or "", re.MULTILINE | re.IGNORECASE)
    return m.group(1).strip() if m else ""


def _origin(mr, tid):
    return f"{mr['id']}#{tid}"


def _actionable(ctx, mr):
    gl = ctx.services.gitlab
    me = getattr(gl, "me", lambda: "")()
    return [t for t in gl.unresolved_threads(mr["id"])
            if t.get("last_author") != me
            and not ctx.ledger.done("fc_handled", _origin(mr, t["id"]))]


def _repo_orientation(ctx, project):
    rb = ctx.services.runbooks.get(project) or ""
    q = [l.lstrip("> ").strip() for l in rb.splitlines() if l.strip().startswith(">")]
    q = q or [l.strip() for l in rb.splitlines() if l.strip() and not l.startswith("#")]
    return " ".join(q[:3])[:400]


def _siblings(ctx, ticket, cur):
    gl = ctx.services.gitlab
    if not ticket or not hasattr(gl, "mrs_for_ticket"):
        return []
    try:
        return [m for m in (gl.mrs_for_ticket(ticket) or []) if m.get("id") != cur][:6]
    except Exception:  # noqa: BLE001
        return []


def _ticket_block(ctx, ticket: str) -> str:
    """Суть тикета для брифа: summary + описание + последние комменты (best-effort)."""
    summ, desc, comments = "", "", []
    try:
        rows = ctx.services.jira.search(f"key = {ticket}")
        if rows:
            summ, desc = rows[0].get("summary", ""), rows[0].get("description", "")
    except Exception:  # noqa: BLE001
        pass
    try:
        comments = (ctx.services.jira.comments(ticket) or [])[-5:]
    except Exception:  # noqa: BLE001
        pass
    block = f"ЗАДАЧА {ticket}" + (f": {summ}" if summ else "")
    if desc:
        block += f"\nОписание: {desc[:1200]}"
    if comments:
        block += "\nКомменты тикета:\n" + "\n".join(f"- {c[:220]}" for c in comments)
    return block


def _task_brief(ctx, mr, ticket, sess, siblings):
    """Компактный контекст ЗАДАЧИ (не дамп): тикет (summary/описание/комменты) + ДИФФ ЭТОГО
    MR (что изменено — предмет ревью) + соседние MR указателями + рунбук + шаги сессии."""
    parts = []
    if ticket:
        parts.append(_ticket_block(ctx, ticket))
    try:                                        # дифф ЭТОГО MR — что реально изменено
        d = ctx.services.gitlab.diff(mr["id"])
        if d:
            parts.append(f"ДИФФ ЭТОГО MR ({mr['id']}, что изменено этим MR):\n{d[:3500]}")
    except Exception:  # noqa: BLE001
        pass
    if siblings:
        parts.append("MR ЗАДАЧИ (полный дифф — тулзой mr_diff при проверке covered):\n"
                     + "\n".join(f"- {m['id']}: {m.get('title', '')}" for m in siblings))
    if (o := _repo_orientation(ctx, mr["project"])):
        parts.append(f"РЕПО: {o}")
    if sess and (d := sess.digest()):
        parts.append("ПРЕДЫДУЩИЕ ШАГИ ПО ЗАДАЧЕ (память сессии: изначальный запрос + что сделано):\n" + d)
    return "\n\n".join(parts)


def _decide_tools(ctx, mr):
    """Read-only тулзы: код по ветке MR (read_file/grep/callers) + дифф соседнего MR."""
    gl = ctx.services.gitlab
    if hasattr(gl, "grep") and hasattr(gl, "file"):
        tools = build_api_analysis_tools(gl, mr["project"], ref=mr.get("branch"))
    else:
        tools = build_analysis_tools(ctx.services.workspace, mr["project"])

    def _mr_diff(a):
        try:
            return gl.diff(a["mr_id"])[:4000]
        except Exception as e:  # noqa: BLE001
            return f"ERROR: {e}"
    tools["mr_diff"] = Tool("mr_diff", [("mr_id", True)], _mr_diff,
                            desc="Показать дифф соседнего MR задачи (для вердикта covered).")

    def _this_diff(_a):
        try:
            return gl.diff(mr["id"])[:4000]
        except Exception as e:  # noqa: BLE001
            return f"ERROR: {e}"
    tools["this_mr_diff"] = Tool("this_mr_diff", [], _this_diff,
                                 desc="Дифф ТЕКУЩЕГО MR — что изменено этим MR (предмет ревью).")

    ticket = parent_ticket(mr)
    jira = getattr(ctx.services, "jira", None)

    def _jira_ticket(a):
        key = a.get("key") or ticket
        if not (jira and key):
            return "нет тикета"
        out = []
        try:
            rows = jira.search(f"key = {key}")
            if rows:
                out.append(f"summary: {rows[0].get('summary', '')}")
                if rows[0].get("description"):
                    out.append("описание: " + rows[0]["description"][:1800])
        except Exception as e:  # noqa: BLE001
            out.append(f"ERROR search: {e}")
        try:
            for c in (jira.comments(key) or [])[-8:]:
                out.append(f"коммент: {c[:300]}")
        except Exception as e:  # noqa: BLE001
            out.append(f"ERROR comments: {e}")
        return "\n".join(out) or "пусто"
    tools["jira_ticket"] = Tool("jira_ticket", [("key", False)], _jira_ticket,
                                desc="Контекст тикета Jira: summary/описание/комменты "
                                     "(без key — текущий тикет задачи).")
    return tools


def _sanitize_decision(out: str) -> str:
    """Срезать деградацию формата: утечку `</think>`, дубль-блок (модель переотвечает с
    `reasoning:` заново), рунавей-хвост (`ignore_*:`), эхо строки-инструкции. Берём ПЕРВЫЙ
    полный блок полей — вердикт/поля и так в начале, парсер читает первое вхождение."""
    out = (out or "").split("</think>")[0].split("<think>")[0]
    starts = [m.start() for m in re.finditer(r"(?mi)^reasoning:", out)]
    if len(starts) >= 2:                      # второй `reasoning:` = переответ → отрезаем
        out = out[starts[0]:starts[1]]
    out = re.split(r"\n(?=ignore[_a-z]*:)", out)[0]            # рунавей-хвост
    out = re.split(r"\nРовно эти \d+ пол", out)[0]             # эхо строки-инструкции
    return out.strip()


def _decide(ctx, mr, t, brief, sess):
    """Агентный decide: модель сама читает код тулзами, затем reasoning→verdict→confidence.
    Консерватизм в коде: неуверенный fix → discuss (не гадаем правку → reqs!18)."""
    loc = f"{t.get('path', '?')}:{t.get('line', 0)}"
    recall = sess.thread_recall(t["id"]) if sess else ""
    user = ((brief + "\n\n" if brief else "")
            + (f"ПО ЭТОМУ ТРЕДУ РАНЬШЕ: {recall}\n\n" if recall else "")
            + f"ЗАМЕЧАНИЕ РЕВЬЮЕРА {t.get('author', 'ревьюер')} на {loc}:\n{t['text']}\n\n"
            + "Разберись СВЕРХУ ВНИЗ: README/доки модуля (что делает, точка входа, потоки "
            + f"данных) → grep/callers (архитектура, кто зовёт) → код у {loc} (read_file). "
            + "this_mr_diff/mr_diff/jira_ticket по нужде. Потом реши полями из инструкции.")
    traj = run_analysis(ctx.services.llm.control, prompts.DECIDE_SYS, user,
                        _decide_tools(ctx, mr),
                        max_steps=ctx.settings.get("fix_comments.decide_steps", 5),
                        log=ctx.log, runbook=ctx.services.usecase_runbooks.get("fix_comments"),
                        max_tokens=ctx.settings.get("fix_comments.decide_max_tokens", 1200))
    out = _sanitize_decision(traj.final or "")          # срезать деградацию формата
    if not _field(out, "verdict"):                       # reasoning переполнил ответ → verdict не выдан:
        reasoning = _field(out, "reasoning") or out      # до-просим РОВНО поля (не молчаливый дефолт)
        forced = ctx.services.llm.control.backend.complete(
            "По этому анализу замечания ревьюера выдай РОВНО поля, без рассуждений:\n"
            + reasoning[:2500] + "\n\nverdict: covered|fix|discuss|ignore\nconfidence: high|low\n"
            "mr: <ref или ->\nreply: <или ->\ntask: <или ->\nwhy: <одна фраза>",
            model="decide", max_tokens=300)
        out = _sanitize_decision(forced) + "\nreasoning: " + reasoning[:600]
    v = _field(out, "verdict").lower()
    verdict = next((x for x in (COVERED, FIX, DISCUSS, IGNORE) if x in v), DISCUSS)
    if verdict == FIX and _field(out, "confidence").lower().startswith("low"):
        verdict = DISCUSS
    return {"verdict": verdict, "mr": _field(out, "mr"), "reply": _field(out, "reply"),
            "task": _field(out, "task"), "why": _field(out, "why") or _field(out, "reasoning")}


def _reply(gl, mr, tid, text):
    gl.reply_thread(mr["id"], tid, text + "\n" + MARKER)


def _mark(ctx, mr, items):
    for t, _ in items:
        ctx.ledger.mark("fc_handled", _origin(mr, t["id"]))


def _do_fixes(ctx, mr, brief, fixes):
    """fix: rebase → кодер в worktree (edit-тулзы) → verify(build+tests) → push → ответ."""
    if not fixes:
        return 0, False, 0, 0
    if ctx.dry_run:
        for t, d in fixes:
            ctx.log.info(f"[dry] починил бы {_origin(mr, t['id'])}: {d.get('task', '')[:80]}")
        return 0, False, 0, 0
    gl = ctx.services.gitlab
    wt = ensure_repo(ctx.settings, gl, mr["project"], mr.get("branch", ""), ctx.log)
    remote = git_authurl(gl, mr["project"])
    if not wt or not rebase_onto(wt, mr.get("target", ""), ctx.log, remote=remote):
        reason = "нет рабочего дерева" if not wt else "конфликт ребейза"
        ctx.log.info(f"{mr['id']}: {reason} — авто-фикс невозможен, треды к человеку")
        _mark(ctx, mr, fixes)
        ctx.ledger.audit("fix_comments.human", mr["id"], "ok", reason, run_id=ctx.run_id)
        return 0, False, 0, len(fixes)

    instr = [f"#{n} [{t.get('path', '')}:{t.get('line', 0)}] {t['text']}"
             + (f" Инструкция: {d['task']}." if d.get("task") and d["task"] != "->" else "")
             for n, (t, d) in enumerate(fixes, 1)]
    summary = ctx.services.llm.coder.implement(
        wt, (brief + "\n\n" if brief else "") + prompts.FIX_COMMENTS_BATCH.format(
            comments="\n\n".join(instr)), system=prompts.CODER_FIX_COMMENT)
    if not (summary["ok"] and summary["files"]):
        ctx.log.info(f"{mr['id']}: кодер не дал правки — к человеку")
        _mark(ctx, mr, fixes)
        return 0, False, 0, len(fixes)
    if not build_ok(ctx.settings, mr["project"], wt, ctx.log, require=True):
        ctx.log.info(f"{mr['id']}: verify красный/не настроен — НЕ пушу, к человеку")
        _mark(ctx, mr, fixes)
        return 0, False, 0, len(fixes)

    pushed = False
    if ctx.acting("push branch", mr["id"]):
        if not push_branch(wt, mr.get("branch", ""), ctx.log, remote=remote):
            raise SkipItem(f"{mr['id']}: push не удался")
        pushed = True
    replied = 0
    for t, _ in fixes:
        if not (pushed and ctx.acting("reply thread", _origin(mr, t["id"]))):
            continue
        change = f"файлы: {', '.join(summary['files'])}. {summary.get('diff_summary', '')}".strip()
        reply = ctx.services.llm.control.backend.complete(
            prompts.FIX_REPLY.format(comment=t["text"], change=change), model="reply").strip()
        _reply(gl, mr, t["id"], reply or f"поправил в {', '.join(summary['files'])}")
        replied += 1
        ctx.ledger.audit("fix_comments.fix", mr["id"], "ok", reply[:80], run_id=ctx.run_id)
    return len(fixes), pushed, replied, 0


@registry.agent("fix_comments.select")
def select_my_mrs(ctx, _p):
    getattr(ctx.services.llm.control.backend, "reset_usage", lambda: None)()
    projects = ctx.settings.get("review.projects", [])
    return ctx.services.gitlab.open_mrs(projects or None)


@registry.agent("fix_comments.one_mr")
def fix_comments_one(ctx, mr):
    gl = ctx.services.gitlab
    threads = _actionable(ctx, mr)
    if not threads:
        raise SkipItem(f"{mr['id']}: нет тредов, ждущих меня")
    ticket = parent_ticket(mr)
    sess = session(ctx, ticket)
    brief = _task_brief(ctx, mr, ticket, sess, _siblings(ctx, ticket, mr["id"]))

    fixes, covered, discuss = [], 0, 0
    for t in threads:
        d = _decide(ctx, mr, t, brief, sess)
        ctx.log.info(f"решение {mr['id']} thread {t['id']}: {d['verdict']}")
        if sess:
            sess.event("decision", d["verdict"], mr=mr["id"], thread=t["id"],
                       why=d.get("why", ""), ref=d.get("mr", ""))
        if d["verdict"] == COVERED:
            if ctx.acting("reply thread", _origin(mr, t["id"])):
                _reply(gl, mr, t["id"], d["reply"] or f"покрывается {d['mr']}")
            ctx.ledger.mark("fc_handled", _origin(mr, t["id"]))
            ctx.ledger.audit("fix_comments.covered", mr["id"], "ok", d["mr"], run_id=ctx.run_id)
            covered += 1
        elif d["verdict"] == FIX:
            fixes.append((t, d))
        else:                                        # discuss / ignore → человеку / скип
            ctx.ledger.mark("fc_handled", _origin(mr, t["id"]))
            if d["verdict"] == DISCUSS:
                discuss += 1
                ctx.ledger.audit("fix_comments.discuss", mr["id"], "ok", d["why"][:60],
                                 run_id=ctx.run_id)

    if sess:                        # персист решений ДО _do_fixes (он может кинуть SkipItem)
        sess.compact_if_needed()
        sess.save()
    fixed, pushed, replied, human = _do_fixes(ctx, mr, brief, fixes)
    ctx.log.info(f"fix {mr['id']}: covered={covered} fixed={fixed} discuss={discuss} человеку={human}")
    if sess:
        sess.event("result", f"covered={covered} fixed={fixed} discuss={discuss} human={human}",
                   mr=mr["id"])
        sess.save()
    return {"mr": mr["id"], "covered": covered, "fixed": fixed, "pushed": pushed,
            "replied": replied, "discuss": discuss, "human": human}


@registry.agent("fix_comments.report")
def report(ctx, results):
    results = [r for r in results if r]
    s = {k: sum(r.get(k, 0) for r in results)
         for k in ("covered", "fixed", "replied", "discuss", "human")}
    ctx.log.info(f"fix-comments готово: MR={len(results)} covered={s['covered']} "
                 f"fixed={s['fixed']} discuss={s['discuss']} human={s['human']}")
    u = getattr(ctx.services.llm.control.backend, "usage_total", None)
    if u:
        ctx.log.info(f"ТОКЕНЫ control: prompt={u['prompt']} cached={u['cached']} "
                     f"completion={u['completion']} calls={u['calls']}")
    return {"mrs": len(results), **s, "details": results}


fix_comments = registry.pipeline("fix_comments", [
    Produce(lambda ctx: None),
    select_my_mrs,
    Filter(lambda m: m.get("mine") and any(not t["resolved"] for t in m.get("threads", []))),
    Limit(lambda ctx: ctx.settings.get("review.max_mrs_per_run", 3)),
    ForEach(fix_comments_one, on_error="collect"),
    report,
])
