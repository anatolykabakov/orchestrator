"""mr_review — чистый вертикальный срез (план §13, §14-Фаза4).

Пайплайн: собрать очередь чужих MR → отсеять свои/cap → ревью каждого → отчёт.
review_one: дифф → read-only ReAct-цикл (сам смотрит callers/код инструментами) → findings
→ verify (отсев ложных) → комменты (под acting-гейтом).
Один плохой MR не рушит остальные (ForEach on_error="collect").
"""
from __future__ import annotations

from ..core import ForEach, Filter, Limit, Produce
from ..core import registry
from ..core.errors import SkipItem
from ..services import (
    build_analysis_tools, build_api_analysis_tools, join_runbooks, parse_findings,
    run_analysis,
)
from . import prompts
from .taskctx import parent_ticket, recall_block, session


@registry.agent("review.select_queue")
def select_queue(ctx, _params):
    gl = ctx.services.gitlab
    projects = ctx.settings.get("review.projects", [])
    queue = getattr(gl, "review_queue", gl.open_mrs)   # прод: MR где я ревьюер; fake: все
    mrs = queue(projects or None)
    ctx.log.info(f"очередь ревью: {len(mrs)} MR")
    return mrs


def _cap(ctx):
    return ctx.settings.get("review.max_mrs_per_run", 3)


@registry.agent("review.one_mr")
def review_one(ctx, mr):
    # dedup: не ревьюим один и тот же head повторно (авто-расписание не спамит).
    sha = mr.get("sha", "")
    if sha and ctx.ledger.done("reviewed", f"{mr['id']}@{sha}"):
        raise SkipItem(f"{mr['id']}: уже ревьюил @{sha[:8]}")
    gl = ctx.services.gitlab
    diff = gl.diff(mr["id"])
    # read-only ReAct-цикл: ревьюер сам подтягивает callers/код инструментами (план §6).
    # Читаем код ИМЕННО с ветки MR через API (дефолтная ветка у нас не стандартизирована
    # и может устареть на сервере; локальное дерево — непонятно на какой ветке). Офлайн
    # (FakeGitlab без grep/file) — старый путь по workspace.
    if hasattr(gl, "grep") and hasattr(gl, "file"):
        tools = build_api_analysis_tools(gl, mr["project"], ref=mr.get("branch"))
        ctx.log.info(f"ревью {mr['id']}: grep по ветке {mr.get('branch')} (gitlab-api)")
    else:
        tools = build_analysis_tools(ctx.services.workspace, mr["project"])
    rb = recall_block(ctx, parent_ticket(mr))          # прошлые решения по задаче (Фаза 5)
    user = ((rb + "\n\n" if rb else "")
            + prompts.REVIEW.format(diff=diff) + "\n\n" + prompts.TOOLS_HINT)
    rb = join_runbooks(ctx.services.usecase_runbooks.get("mr_review"),
                       ctx.services.runbooks.get(mr["project"]))
    traj = run_analysis(ctx.services.llm.control, prompts.REVIEW_SYS, user, tools,
                        max_steps=4, log=ctx.log, runbook=rb)
    findings = parse_findings(traj.final)
    # детерминированный отсев самоотклонённых «findings» (flash-модель рассуждает вслух
    # и сама заключает, что дефекта нет) — verify их пропускает, поэтому режем до него
    _reject = ("не подтвержд", "не является дефект", "это не дефект", "ложное срабат",
               "лишняя работа", "дефекта нет", "не дефект")
    findings = [f for f in findings
                if f.get("note") and not any(m in f["note"].lower() for m in _reject)]

    kept = []
    for f in findings:
        v = ctx.services.llm.control.verify(
            prompts.VERIFY.format(finding=f.get("note", ""), diff=diff)
        )
        if v["ok"]:
            kept.append(f)

    posted = 0
    for f in kept:
        if ctx.acting("post review comment", f"{mr['id']} L{f['line']}"):
            ctx.services.gitlab.post_comment(mr["id"], f["line"], f["note"])
            posted += 1
        ctx.ledger.audit("review.comment", mr["id"],
                         "ok" if not ctx.dry_run else "dry", f["note"][:60],
                         run_id=ctx.run_id)
    # отметить head как отревьюенный (и при 0 findings) — только когда реально писали
    if sha and not ctx.dry_run:
        ctx.ledger.mark("reviewed", f"{mr['id']}@{sha}")
    # задача=сессия: трейс ревью + findings в память тикета (указатели-не-дампы)
    sess = session(ctx, parent_ticket(mr))
    if sess:
        sess.event("review-run", f"{mr['id']} ({mr.get('branch', '')}): "
                   f"findings={len(kept)} posted={posted}", mr=mr["id"])
        sess.record_trajectory(traj, label=f"review {mr['id']}")
        for f in kept:
            sess.event("finding", f.get("note", ""), mr=mr["id"], line=f.get("line", 0))
        sess.compact_if_needed()
        sess.save()
    return {"mr": mr["id"], "findings": kept, "posted": posted,
            "tool_steps": len(traj.steps)}


@registry.agent("review.report")
def report(ctx, results):
    results = [r for r in results if r]
    total = sum(len(r["findings"]) for r in results)
    posted = sum(r["posted"] for r in results)
    tool_steps = sum(r.get("tool_steps", 0) for r in results)
    ctx.log.info(f"ревью готово: MR={len(results)} findings={total} "
                 f"posted={posted} tool_calls={tool_steps}")
    return {"reviewed": len(results), "findings": total, "posted": posted,
            "tool_steps": tool_steps, "details": results}


mr_review = registry.pipeline("mr_review", [
    Produce(lambda ctx: None),               # источник: игнорируем job-params
    select_queue,
    Filter(lambda m: not m.get("mine")),     # чужие MR
    Limit(_cap),                             # cap из settings
    ForEach(review_one, on_error="collect"),
    report,
])
