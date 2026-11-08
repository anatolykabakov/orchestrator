"""task — тикет → план → правка по шагу → MR (через opencode).

План — чистый трансформ `ctx.services.opencode.ask`; правка — `ctx.services.opencode.run` в
worktree (opencode сам читает код + MCP, не угадывает), затем коммит+verify+push под acting-гейтом.
Инвариант «1 задача × 1 репо = 1 MR»: есть MR задачи в репо → правка в его ветку, иначе новый MR.
"""

from __future__ import annotations

import os
import re
import subprocess

from ..core import ForEach, registry
from ..core.errors import SkipItem
from ..services import (
    build_ok,
    coder_preamble,
    ensure_repo,
    fresh_worktree,
    git_authurl,
    push_branch,
)
from . import prompts


def _field(block: str, name: str) -> str:
    m = re.search(rf"^{name}:\s*(.*)$", block, re.MULTILINE)
    return m.group(1).strip() if m else ""


def _parse_steps(text: str) -> list[dict]:
    steps = []
    for block in re.split(r"^===\s*step\s*===\s*$", text or "", flags=re.MULTILINE):
        block = block.strip()
        if block:
            steps.append(
                {
                    "repo": _field(block, "repo"),
                    "title": _field(block, "title"),
                    "action": _field(block, "action"),
                }
            )
    return steps


def _commit(wt: str, msg: str) -> list[str]:
    """opencode не коммитит — коммитим правку сами (push отдаёт HEAD). [] если пусто."""

    def g(*a):
        return subprocess.run(["git", "-C", wt, *a], capture_output=True, text=True).stdout.strip()

    if not g("status", "--porcelain"):
        return []
    g("add", "-A")
    subprocess.run(["git", "-C", wt, "commit", "-q", "-m", msg, "--no-verify"], capture_output=True)
    return g("diff", "--name-only", "HEAD~1..HEAD").split()


@registry.agent("task.plan")
def plan(ctx, ticket):
    tk = ticket if isinstance(ticket, dict) else {"id": str(ticket)}
    body = (f"{tk.get('id', '')}: {tk.get('summary', '')}\n{tk.get('description', '')}").strip()
    steps = _parse_steps(ctx.services.opencode.ask(prompts.PLAN.format(ticket=body)))
    if not steps:
        raise SkipItem(f"пустой план для {tk.get('id')}")
    ctx.log.info(f"план {tk.get('id')}: {len(steps)} шаг(ов)")
    return {"ticket": tk, "steps": steps}


def work(ctx, repo: str, task_desc: str, origin: str, ticket: str = "") -> str:
    """Сделать правку в repo → MR-ref или ''. opencode правит в worktree, память — сессия задачи."""
    gl = ctx.services.gitlab
    existing = gl.mrs_for_ticket(ticket, repo) if ticket else []
    if existing:  # уже есть MR задачи в репо → в его ветку
        mr_ref, branch, new = existing[0]["id"], existing[0]["branch"], False
        wt = ensure_repo(ctx.settings, gl, repo, branch, ctx.log)
    else:  # первого MR нет → новая ветка/MR
        branch = ("orc/" + re.sub(r"[^A-Za-z0-9._-]+", "-", origin).strip("-"))[:48]
        wt, new = (
            fresh_worktree(ctx.settings, gl, repo, gl.default_branch(repo), branch, ctx.log),
            True,
        )
        mr_ref = ""
    if not wt:
        return ""
    octkt = ticket or repo.replace("/", "-")
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    resume = ctx.ledger.get_state(f"opencode.session.{octkt}", "") or ""
    coder_msg = (
        prompts.CODER_IMPLEMENT
        + "\n\n"
        + coder_preamble(
            ctx.services.usecase_runbooks.get("fix_pipeline"), ctx.services.runbooks.get(repo)
        )
        + f"Сделай правку в этом репо: {task_desc}\n\n"
        "У тебя read/grep/edit/bash и MCP. Не угадывай — найди поиском. "
        "Внеси правку инструментами edit/write и остановись (не коммить)."
    )
    final, sid = ctx.services.opencode.run(
        coder_msg,
        cwd=wt,
        resume=resume,
        stream_path=os.path.join(tracedir, f"oc-task-{ctx.run_id}.jsonl"),
    )
    if sid:
        ctx.ledger.set_state(f"opencode.session.{octkt}", sid)
        ctx.services.opencode.dump_session(
            sid, wt, os.path.join(tracedir, f"oc-session-{ctx.run_id}.md")
        )
    if not _commit(wt, f"orc: {task_desc[:60]}"):
        ctx.log.info(f"{repo}: кодер не дал правок — {final[:120]}")
        return ""
    if not build_ok(ctx.settings, repo, wt, ctx.log):
        return ""
    if not ctx.acting("push cross-repo change", f"{repo} ({origin})"):
        return ""  # dry — не пушим/не открываем
    if not push_branch(wt, branch, ctx.log, remote=git_authurl(gl, repo)):
        return ""
    if not new:
        return mr_ref  # та же MR задачи, +изменение
    return gl.create_mr(
        repo,
        branch,
        gl.default_branch(repo),
        f"[orc] {task_desc[:60]}",
        f"Автоправка по делегации ревью.\n\nОтносится к: {origin}",
    )


@registry.agent("task.run")
def task_one(ctx, ticket):
    """Явный запуск: тикет → план → по шагам work() → MR (под acting-гейтом)."""
    key = ticket["id"] if isinstance(ticket, dict) else str(ticket)
    tk = {"id": key}
    try:  # тело тикета в план (иначе план пустой)
        rows = ctx.services.jira.search(f"key = {key}")
        if rows:
            tk.update(
                summary=rows[0].get("summary", ""), description=rows[0].get("description", "")
            )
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


# Пайплайн над списком тикетов: падение одного не топит остальные (collect)
task = registry.pipeline(
    "task",
    [
        ForEach(task_one, on_error="collect"),
    ],
)
