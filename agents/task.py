"""task — тикет → план → правка по шагу → MR (через opencode, в ОДНОЙ сессии задачи).

План — первый ход сессии задачи (orc-reader, cwd=workspace ~/atom): агент сам изучает код и
отдаёт шаги. Шаги — ходы кодера в той же сессии (orc-coder), правка в каталоге репы шага;
коммит+verify+push под acting-гейтом — оркестрация. Дальше по этой же сессии идут ревью и CI
(fix_comments/fix_pipeline). Инвариант «1 задача × 1 репо = 1 MR»: есть MR задачи в репо →
правка в его ветку, иначе новый MR.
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
    repo_lock,
)
from . import prompts
from .taskctx import (
    READER,
    coder_turn,
    lockdir,
    mark_seen,
    repo_dir,
    repo_dir_for,
    save_session,
    session_key,
    task_session,
    tools_note,
    tracedir,
    workspace,
)

PLAN_HEAD = """Ты C++ разработчик ADAS. Берёшь задачу в работу: изучи код и составь план по шагам.
Пока ничего не правь. cwd — общий каталог реп ({ws}); известные репы (проект GitLab → каталог):
{repos}
В поле repo шага — путь проекта GitLab (group/proj). Найденные решения и ограничения
перечисли после плана блоком === notes === — они понадобятся дальше по задаче.

"""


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
    """Первый ход сессии задачи: план по шагам (повторный запуск — резюм той же сессии)."""
    tk = ticket if isinstance(ticket, dict) else {"id": str(ticket)}
    body = (f"{tk.get('id', '')}: {tk.get('summary', '')}\n{tk.get('description', '')}").strip()
    key = session_key(ticket=tk.get("id", ""))
    sid = task_session(ctx, key)
    repos = "\n".join(
        f"- {p} → {repo_dir_for(ctx, p)}/" for p in (ctx.settings.get("checkouts", {}) or {})
    )
    head = PLAN_HEAD.format(ws=workspace(ctx), repos=repos or "- (см. каталоги cwd)")
    if sid:
        head = "Перепланируй задачу с учётом уже сделанного в этой сессии.\n\n" + head
    final, new = ctx.services.opencode.run(
        tools_note(sid) + head + prompts.PLAN.format(ticket=body),
        cwd=workspace(ctx),
        resume=sid,
        agent=READER,
        stream_path=os.path.join(tracedir(ctx), f"oc-plan-{ctx.run_id}.jsonl"),
    )
    save_session(ctx, key, new or sid, "plan")
    steps = _parse_steps(final)
    if not steps:
        raise SkipItem(f"пустой план для {tk.get('id')}")
    ctx.ledger.set_state(f"task.{tk.get('id', '')}.plan", (final or "")[:4000])
    ctx.log.info(f"план {tk.get('id')}: {len(steps)} шаг(ов)")
    return {"ticket": tk, "steps": steps}


def work(ctx, repo: str, task_desc: str, origin: str, ticket: str = "") -> str:
    """Сделать правку в repo → MR-ref или ''. Ход кодера в сессии задачи, правка в каталоге репы."""
    with repo_lock(lockdir(ctx), repo):
        return _work(ctx, repo, task_desc, origin, ticket)


def _work(ctx, repo: str, task_desc: str, origin: str, ticket: str) -> str:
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
    key = session_key(ticket=ticket or repo.replace("/", "-"))
    coder_msg = (
        prompts.CODER_IMPLEMENT
        + "\n\n"
        + coder_preamble(
            ctx.services.usecase_runbooks.get("fix_pipeline"), ctx.services.runbooks.get(repo)
        )
        + f"Шаг задачи {ticket or origin}: {task_desc}\n\n"
        f"Правь ТОЛЬКО в каталоге {repo_dir(ctx, wt)}/ (относительные пути от cwd), ветка "
        f"{branch} уже вычекана там. Контекст ты собрал на этапе плана — сразу к правке, короткий "
        "поиск ок. Не угадывай имена — найди поиском. Внеси правку edit/write и остановись "
        "(не коммить)."
    )
    final, _ = coder_turn(
        ctx, coder_msg, key=key, sid=task_session(ctx, key), repo_path=wt, tag="task"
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
    head = subprocess.run(
        ["git", "-C", wt, "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    if not new:
        mark_seen(ctx, key, mr_ref, head)
        return mr_ref  # та же MR задачи, +изменение
    ref = gl.create_mr(
        repo,
        branch,
        gl.default_branch(repo),
        f"[{ticket}] {task_desc[:60]}" if ticket else f"[orc] {task_desc[:60]}",
        f"{task_desc}\n\nЗадача: {ticket or origin}",
    )
    if ref:
        mark_seen(ctx, key, ref, head)
    return ref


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
