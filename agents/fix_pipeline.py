"""fix_pipeline — довести СВОЙ MR до мёржабл (план §13; local_coder fix-pipeline).

Упорядоченные действия ближайшего MR:
  1. rebase-если-отстаёт — детерминированно, без LLM;
  2. красный CI:
       • инфра-флейк → retry — детерминированно;
       • код-поломка → ДИАГНОСТИКА read-only ReAct-циклом (локализовать причину по
         трейсу, читая код инструментами) → coder.implement фикс → build-gate → push.
Инфра-ветка/rebase — 0 LLM. Дорогой кодер — только на код-поломку.
Всё наружу — под acting-гейтом.
"""
from __future__ import annotations

import os
import subprocess

from ..core import ForEach, Limit, Produce
from ..core import registry
from ..core.errors import SkipItem
from ..services import (
    build_analysis_tools, build_ok, coder_preamble, ensure_repo, git_authurl, join_runbooks,
    push_branch, run_analysis,
)
from . import prompts
from .taskctx import parent_ticket, recall_block, session


def _note(ctx, mr, kind, text, traj=None):
    """Записать действие пайплайна в сессию задачи (память по тикету)."""
    sess = session(ctx, parent_ticket(mr))
    if not sess:
        return
    if traj is not None:
        sess.record_trajectory(traj, label=f"fix_pipeline {mr['id']}")
    sess.event(kind, text, mr=mr["id"])
    sess.compact_if_needed()
    sess.save()

_CXX = (".cpp", ".hpp", ".h", ".cc", ".cxx", ".hh")


def _git(wt, *a):
    return subprocess.run(["git", "-C", wt, *a], capture_output=True, text=True)


def _lint_fix(ctx, mr) -> list[str]:
    """Детерминированный clang-format по изменённым C++ файлам MR (БЕЗ LLM).

    Берём ту же версию clang-format, что CI (через pre-commit, если есть),
    форматируем изменённые файлы, коммитим и пушим под acting-гейтом.
    """
    branch = mr.get("branch", "")
    wt = ensure_repo(ctx.settings, ctx.services.gitlab, mr["project"], branch, ctx.log)
    if not wt or not os.path.isdir(wt):        # lint правит реальные файлы — нужно дерево на диске
        raise SkipItem(f"{mr['id']}: нет рабочего дерева для lint-фикса")
    changed = [f for f in ctx.services.gitlab.changed_files(mr["id"]) if f.endswith(_CXX)]
    if not changed:
        raise SkipItem(f"{mr['id']}: нет C++ файлов для форматирования")
    try:  # хук lmb — это `clang-format -i`; зовём бинарь напрямую (версия = та, что в PATH)
        subprocess.run(["clang-format", "-i", *changed], cwd=wt, capture_output=True, text=True)
    except FileNotFoundError:
        raise SkipItem(f"{mr['id']}: clang-format не установлен на хосте")
    if not _git(wt, "status", "--porcelain").stdout.strip():
        raise SkipItem(f"{mr['id']}: clang-format ничего не изменил (линт не воспроизвёлся)")
    _git(wt, "add", *changed)
    c = _git(wt, "-c", "user.name=Anatoly Kabakov",
             "-c", "user.email=anatoly.kabakov@mail.ru",
             "commit", "-m", "style: apply clang-format")
    if c.returncode != 0:
        raise SkipItem(f"{mr['id']}: commit lint-фикса упал: {(c.stderr or c.stdout)[:120]}")
    pushed = ctx.acting("push lint fix", f"{mr['id']} ({branch})")
    if pushed:
        p = _git(wt, "push", "origin", f"HEAD:{branch}")
        if p.returncode != 0:
            raise SkipItem(f"{mr['id']}: push lint-фикса упал: {p.stderr[:120]}")
    ctx.ledger.audit("fix_pipeline.lint_fix", mr["id"], "ok" if pushed else "dry",
                     ",".join(changed)[:80], run_id=ctx.run_id)
    return changed


@registry.agent("fix_pipeline.select")
def select_mrs(ctx, _params):
    gl = ctx.services.gitlab
    projects = ctx.settings.get("review.projects", [])
    cands = [m for m in gl.open_mrs(projects or None)
             if m.get("mine") and (gl.is_behind(m["id"]) or gl.ci(m["id"])["status"] == "failed")]
    ctx.log.info(f"MR к доводке: {len(cands)}")
    return cands


@registry.agent("fix_pipeline.one_mr")
def fix_pipeline_one(ctx, mr):
    gl = ctx.services.gitlab
    actions: list[str] = []
    diagnose_steps = 0

    # 1. rebase-если-отстаёт (детерминированно; при конфликте серверный rebase не поможет)
    if gl.is_behind(mr["id"]) and not mr.get("has_conflicts"):
        rb = ctx.acting("rebase", mr["id"])
        if rb:
            gl.rebase(mr["id"])
        actions.append("rebase")
        ctx.ledger.audit("fix_pipeline.rebase", mr["id"],
                         "ok" if rb else "dry", "", run_id=ctx.run_id)
        _note(ctx, mr, "rebase", mr["id"])

    # 2. CI
    ci = gl.ci(mr["id"])
    if ci["status"] != "failed":
        if not actions:
            raise SkipItem(f"{mr['id']}: зелёный и свежий — делать нечего")
        return {"mr": mr["id"], "actions": actions, "diagnose_steps": 0, "pushed": False}

    if ci.get("kind") == "infra":
        # инфра-флейк → retry (детерминированно, без кодера)
        rt = ctx.acting("retry pipeline", mr["id"])
        if rt:
            gl.retry_pipeline(mr["id"])
        actions.append("retry")
        ctx.ledger.audit("fix_pipeline.retry", mr["id"],
                         "ok" if rt else "dry", "infra flake", run_id=ctx.run_id)
        return {"mr": mr["id"], "actions": actions, "diagnose_steps": 0, "pushed": False}

    # дедуп по head-sha: не долбить один и тот же head каждые 20 мин (lint/code-fix пушат).
    # помечаем head как «пробовали» ДО попытки (live): застрявший MR не зациклит пуши —
    # ждём новый push автора (новый sha). В dry — без отметки (превью повторяемо).
    tag = f"{mr['id']}@{mr.get('sha', '')}"
    if not ctx.dry_run:
        if ctx.ledger.done("fp_push", tag):
            raise SkipItem(f"{mr['id']}: этот head уже пробовали фиксить — жду новый push")
        ctx.ledger.mark("fp_push", tag)

    if ci.get("kind") == "lint":
        # линт (clang-format) → детерминированный формат-фикс, БЕЗ LLM
        changed = _lint_fix(ctx, mr)
        actions.append("lint-fix")
        _note(ctx, mr, "lint-fix", f"{mr['id']}: {', '.join(changed)}" if changed else mr["id"])
        return {"mr": mr["id"], "actions": actions, "diagnose_steps": 0,
                "pushed": not ctx.dry_run, "files": changed}

    # код-поломка → диагностика инструментами, затем кодер-фикс
    tools = build_analysis_tools(ctx.services.workspace, mr["project"])
    trace = gl.trace(mr["id"])
    rb = recall_block(ctx, parent_ticket(mr))          # прошлые фиксы/решения по задаче (Фаза 5)
    user = ((rb + "\n\n" if rb else "")
            + prompts.DIAGNOSE.format(trace=trace) + "\n\n" + prompts.TOOLS_HINT)
    rb = join_runbooks(ctx.services.usecase_runbooks.get("fix_pipeline"),
                       ctx.services.runbooks.get(mr["project"]))
    dtraj = run_analysis(ctx.services.llm.control, prompts.DIAGNOSE_SYS, user, tools,
                         max_steps=4, log=ctx.log, runbook=rb)
    diagnose_steps = len(dtraj.steps)
    diagnosis = dtraj.final.strip()
    if not diagnosis:
        raise SkipItem(f"{mr['id']}: не удалось локализовать причину")

    wt = ensure_repo(ctx.settings, gl, mr["project"], mr.get("branch", ""), ctx.log)
    if not wt:
        raise SkipItem(f"{mr['id']}: не удалось получить рабочее дерево для фикса")
    summary = ctx.services.llm.coder.implement(
        wt, coder_preamble(ctx.services.usecase_runbooks.get("fix_pipeline"),
                           ctx.services.runbooks.get(mr["project"]))
        + prompts.FIX_CI.format(diagnosis=diagnosis),
        system=prompts.CODER_FIX_CI,
    )
    if not (summary["ok"] and summary["files"]):
        raise SkipItem(f"{mr['id']}: фикс не озеленил")
    if not build_ok(ctx.settings, mr["project"], wt, ctx.log):
        raise SkipItem(f"{mr['id']}: сборка красная — фикс не пушу")

    pushed = False
    if ctx.acting("push branch", mr["id"]):
        if not push_branch(wt, mr.get("branch", ""), ctx.log, remote=git_authurl(gl, mr["project"])):
            raise SkipItem(f"{mr['id']}: push фикса не удался")
        pushed = True
    actions.append("code-fix")
    ctx.ledger.audit("fix_pipeline.code_fix", mr["id"],
                     "ok" if pushed else "dry", diagnosis[:60], run_id=ctx.run_id)
    _note(ctx, mr, "code-fix", diagnosis[:200], traj=dtraj)
    return {"mr": mr["id"], "actions": actions, "diagnose_steps": diagnose_steps,
            "pushed": pushed, "files": summary["files"]}


@registry.agent("fix_pipeline.report")
def report(ctx, results):
    results = [r for r in results if r]
    acts = [a for r in results for a in r["actions"]]
    diag = sum(r["diagnose_steps"] for r in results)
    ctx.log.info(f"fix-pipeline готово: MR={len(results)} "
                 f"actions={acts} diagnose_tool_calls={diag}")
    return {"mrs": len(results), "actions": acts, "diagnose_steps": diag, "details": results}


fix_pipeline = registry.pipeline("fix_pipeline", [
    Produce(lambda ctx: None),
    select_mrs,
    Limit(lambda ctx: ctx.settings.get("review.max_mrs_per_run", 3)),
    ForEach(fix_pipeline_one, on_error="collect"),
    report,
])
