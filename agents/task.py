"""task — тикет → спека → MR (план §13, §14-Фаза3), с grounded self-correction + judge.

Минимальный, но честный срез: plan → по шагу (worktree → coder.implement с
внутренним циклом build/test → judge-пасс → open MR под acting-гейтом).
Открытие MR детерминированно гейтится ctx.acting (в dry — только намерение).
"""
from __future__ import annotations

import re

from ..core import ForEach
from ..core import registry
from ..core.errors import SkipItem
from ..services import (
    build_analysis_tools, build_ok, coder_preamble, ensure_repo, fresh_worktree,
    git_authurl, parse_verdict, push_branch, run_analysis,
)
from . import backlog, prompts
from .taskctx import recall_block, session


def _field(block: str, name: str) -> str:
    m = re.search(rf"^{name}:\s*(.*)$", block, re.MULTILINE)
    return m.group(1).strip() if m else ""


def _parse_steps(text: str) -> list[dict]:
    steps = []
    for block in re.split(r"^===\s*step\s*===\s*$", text, flags=re.MULTILINE):
        block = block.strip()
        if not block:
            continue
        steps.append({
            "repo": _field(block, "repo"),
            "title": _field(block, "title"),
            "action": _field(block, "action"),
        })
    return steps


@registry.agent("task.plan")
def plan(ctx, ticket):
    tk = ticket if isinstance(ticket, dict) else {"id": str(ticket)}
    body = (f"{tk.get('id', '')}: {tk.get('summary', '')}\n{tk.get('description', '')}").strip()
    text = ctx.services.llm.control.backend.complete(
        prompts.PLAN.format(ticket=body), model="plan"
    )
    steps = _parse_steps(text)
    if not steps:
        raise SkipItem(f"пустой план для {tk.get('id')}")
    ctx.log.info(f"план {tk.get('id')}: {len(steps)} шаг(ов)")
    return {"ticket": tk, "steps": steps}


@registry.agent("task.work_step")
def work_step(ctx, step):
    # worktree (в проде — ctx.services.git.worktree_create); в MVP символически
    wt = f"/worktree/{step['repo']}"

    # grounded self-correction: implement → build/test → фидбэк → до 3 итераций
    summary = None
    for attempt in range(1, 4):
        summary = ctx.services.llm.coder.implement(
            wt, prompts.IMPLEMENT.format(action=step["action"]),
            system=prompts.CODER_IMPLEMENT,
        )
        build_ok = _build_gate(ctx, step, summary)
        if build_ok:
            break
        ctx.log.warn(f"build красный (attempt {attempt}), фидбэк кодеру")
    else:
        raise SkipItem(f"{step['repo']}: не удалось озеленить за 3 итерации")

    # judge-пасс перед MR — read-only ReAct-цикл: судья сам смотрит вызывающих,
    # а не верит тексту диффа (те же инструменты, что у ревью)
    tools = build_analysis_tools(ctx.services.workspace, step["repo"])
    user = (prompts.JUDGE.format(action=step["action"], diff=summary["diff_summary"])
            + "\n\n" + prompts.TOOLS_HINT)
    jtraj = run_analysis(ctx.services.llm.control, prompts.JUDGE_SYS, user, tools,
                         max_steps=4, log=ctx.log,
                         runbook=ctx.services.runbooks.get(step["repo"]))
    v = parse_verdict(jtraj.final)
    if not v["ok"]:
        raise SkipItem(f"{step['repo']}: judge отклонил ({v['reason']})")

    # open MR — детерминированно под acting-гейтом
    opened = ctx.acting("open MR", f"{step['repo']}: {step['title']}")
    ctx.ledger.audit("task.open_mr", step["repo"],
                     "ok" if opened else "dry", step["title"], run_id=ctx.run_id)
    return {"repo": step["repo"], "title": step["title"], "opened": opened,
            "files": summary["files"], "judge_steps": len(jtraj.steps)}


def _build_gate(ctx, step, summary) -> bool:
    """В MVP build зелёный, если кодер тронул файлы. В проде — реальная сборка/ctest."""
    return bool(summary.get("ok") and summary.get("files"))


def work(ctx, repo: str, task_desc: str, origin: str, ticket: str = "") -> str:
    """Способность: сделать правку в repo → MR. Вернуть MR-ref или ''.

    Инвариант «1 задача × 1 репо = 1 MR»: если у задачи уже есть MR в этом репо —
    правка идёт В ЕГО ВЕТКУ (не плодим MR); иначе открываем первый. Открыть/дополнить MR —
    зона task, не fix-comments. Всё наружу под acting-гейтом.
    """
    gl = ctx.services.gitlab
    existing = gl.mrs_for_ticket(ticket, repo) if ticket else []
    if existing:                                          # уже есть MR задачи в репо → в него
        mr_ref, branch, new = existing[0]["id"], existing[0]["branch"], False
        wt = ensure_repo(ctx.settings, gl, repo, branch, ctx.log)
    else:                                                 # первого MR в репо нет → создаём
        branch = ("orc/" + re.sub(r"[^A-Za-z0-9._-]+", "-", origin).strip("-"))[:48]
        wt, new = fresh_worktree(ctx.settings, gl, repo,
                                 gl.default_branch(repo), branch, ctx.log), True
        mr_ref = ""
    if not wt:
        return ""
    pre = coder_preamble(ctx.services.usecase_runbooks.get("fix_pipeline"),
                         ctx.services.runbooks.get(repo))
    rb = recall_block(ctx, ticket)                     # прошлые решения по задаче (Фаза 5)
    summary = ctx.services.llm.coder.implement(
        wt, (rb + "\n\n" if rb else "") + pre + f"Сделай правку в этом репо: {task_desc}",
        system=prompts.CODER_IMPLEMENT)
    if not (summary["ok"] and summary["files"]):
        return ""
    if not build_ok(ctx.settings, repo, wt, ctx.log):
        return ""
    if not ctx.acting("push cross-repo change", f"{repo} ({origin})"):
        return ""                                         # dry — не пушим/не открываем
    if not push_branch(wt, branch, ctx.log, remote=git_authurl(gl, repo)):
        return ""
    if not new:
        return mr_ref                                     # та же MR задачи, +изменение
    return gl.create_mr(repo, branch, gl.default_branch(repo), f"[orc] {task_desc[:60]}",
                        f"Автоправка по делегации ревью.\n\nОтносится к: {origin}")


def _work_backlog(ctx, ticket) -> int:
    """② ack → work → ③ done+result по open-пунктам orc-backlog тикета."""
    jira = ctx.services.jira
    key = ticket["id"] if isinstance(ticket, dict) else ticket
    sess = session(ctx, key)
    done = 0
    for it in backlog.by_status(backlog.state(jira, key), backlog.OPEN):
        if ctx.acting("ack backlog", it["origin"]):
            backlog.ack(jira, key, it)                     # ② принято, делаю
        mr = work(ctx, it["repo"], it["task"], it["origin"], ticket=key)
        if not mr:
            ctx.log.info(f"task: {it['origin']} не сделан (dry/не озеленил)")
            if sess:
                sess.event("task-skip", f"{it['origin']} не сделан (dry/не озеленил)", repo=it["repo"])
            continue
        if ctx.acting("done backlog", it["origin"]):
            backlog.done(jira, key, it, mr)                # ③ результат владельцу (steer-back)
        ctx.ledger.audit("task.backlog_done", key, "ok", f"{it['origin']} → {mr}",
                         run_id=ctx.run_id)
        if sess:
            sess.event("task-done", f"{it['origin']} → {mr}", repo=it["repo"])
        done += 1
    if sess:
        sess.compact_if_needed()
        sess.save()
    return done


@registry.agent("task.run")
def task_one(ctx, ticket):
    """Явный запуск (утилита/чат/джоба): тикет → план → по шагам work() → MR (acting-гейт).

    Backlog-driven путь ЗАМОРОЖЕН (см. _work_backlog) — он для будущей коммуникации
    моделей (агент эмитит делегированную работу в orc-backlog, другой подхватывает).
    Сейчас task делает тикет НАПРЯМУЮ и только по явному запросу.
    """
    key = ticket["id"] if isinstance(ticket, dict) else str(ticket)
    tk = {"id": key}
    try:                                           # тело тикета в план (без него план пустой)
        rows = ctx.services.jira.search(f"key = {key}")
        if rows:
            tk.update(summary=rows[0].get("summary", ""),
                      description=rows[0].get("description", ""))
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"task {key}: jira недоступна ({type(e).__name__}) — план по одному id")
    try:
        steps = plan(ctx, tk)["steps"]
    except SkipItem as e:
        ctx.log.info(f"task {key}: {e}")
        return {"ticket": key, "steps": 0, "opened": 0, "note": str(e)}
    results = []
    for s in steps:
        mr = work(ctx, s["repo"], s["action"], origin=key, ticket=key)
        results.append({"repo": s["repo"], "title": s["title"], "mr": mr or "(dry/не сделан)"})
        ctx.log.info(f"task {key} / {s['repo']}: {mr or 'dry/не сделан'}")
    opened = sum(1 for r in results if r["mr"] and not r["mr"].startswith("("))
    return {"ticket": key, "steps": len(steps), "opened": opened, "details": results}


# Пайплайн над списком тикетов: падение одного тикета не топит остальные (collect)
task = registry.pipeline("task", [
    ForEach(task_one, on_error="collect"),
])
