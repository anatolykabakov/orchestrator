"""fix_pipeline — довести СВОЙ MR до мёржабл (план §13; local_coder fix-pipeline).

Упорядоченные действия ближайшего MR:
  1. rebase-если-отстаёт — детерминированно, без LLM;
  2. красный CI:
       • инфра-флейк → retry — детерминированно;
       • код-поломка → ход кодера в СЕССИИ ЗАДАЧИ (она знает, что меняла): причина по трейсу
         и правка одним ходом → build-gate → push. Чужой MR (--mr) — своя сессия по MR.
Инфра-ветка/rebase — 0 LLM. Дорогой кодер — только на код-поломку.
Всё наружу — под acting-гейтом.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys

from ..core import ForEach, Limit, Produce
from ..core import registry
from ..core.errors import SkipItem
from ..services import build_ok, coder_preamble, repo_lock
from ..services.gitlab_live import trace_errors
from . import prompts
from .taskctx import (
    coder_turn,
    lockdir,
    mark_seen,
    open_task_session,
    parent_ticket,
    repo_dir,
    session_key,
)

FIX_CI_TURN = """CI на {mr} красный (head {sha}). Ошибки из трейса:
{trace}

Найди причину в коде и почини — что ты менял в задаче, ты знаешь. Причина — миграция API в
соседней репе: найди эталон (как тот же потребитель сделан там) через gitlab_grep/gitlab_file и
зеркаль ПОЛНОСТЬЮ (имя И тип/payload), а не «чтобы скомпилилось». Короткая проверка по коду — ок,
затем СРАЗУ правь. Правь ТОЛЬКО в каталоге {repo_dir}/ (относительные пути от cwd), ветка MR
вычекана там; соседние репы только читай. Не коммить, сборку не запускай.
Последней строкой ответа: `cause: <что было не так>`."""


def _fix_msg(diagnosis: str) -> str:
    """Сообщение коммита из строки cause: диагноза (без AI-атрибуции)."""
    for ln in (diagnosis or "").splitlines():
        if ln.strip().lower().startswith("cause:"):
            return "fix: " + ln.split(":", 1)[1].strip()[:70]
    return "fix: resolve red CI"


def _note(ctx, mr, kind, text):
    """Действие пайплайна в журнал (память по задаче теперь в сессиях opencode)."""
    ctx.ledger.audit(f"fix_pipeline.{kind}", mr["id"], "note", text[:200], run_id=ctx.run_id)


_CXX = (".cpp", ".hpp", ".h", ".cc", ".cxx", ".hh")


def _pinned_cf_version(wt_path: str) -> str:
    """Версия clang-format, которую пинит CI — из .pre-commit-config.yaml (mirrors-clang-format)."""
    cfg = os.path.join(wt_path, ".pre-commit-config.yaml")
    if not os.path.exists(cfg):
        return ""
    with open(cfg, encoding="utf-8") as f:
        m = re.search(r"mirrors-clang-format.*?rev:\s*v?([0-9][0-9.]*)", f.read(), re.S)
    return m.group(1) if m else ""


def _clang_format_bin(ver: str, log=None) -> str:
    """Бинарь clang-format ТОЧНО версии ver (= CI). Ставим wheel в user-site, если надо.
    Возвращает путь или '' — вызывающий трактует '' как fail-closed (к человеку)."""

    def _match(path):
        if not path:
            return False
        try:
            out = subprocess.run(
                [path, "--version"], capture_output=True, text=True, timeout=30
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return False
        return ver in out

    cand = os.path.expanduser("~/.local/bin/clang-format")
    if _match(cand):
        return cand
    if _match(shutil.which("clang-format")):
        return shutil.which("clang-format")
    try:  # идемпотентно: wheel pin == rev CI
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--user", "--quiet", f"clang-format=={ver}"],
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as e:
        if log:
            log.warn(f"clang-format=={ver} install: {e}")
    return cand if _match(cand) else ""


def _lint_fix(ctx, mr) -> list[str]:
    """Детерминированный clang-format по изменённым C++ файлам MR (БЕЗ LLM), в одноразовом worktree.
    Версия clang-format пинится из .pre-commit-config.yaml (= CI) и гоняется НАПРЯМУЮ — venv-машинерия
    pre-commit на хосте хрупкая (манифест/venv), а голый clang-format из PATH mismatch'ит версию CI.
    """
    git = ctx.services.git
    branch = mr.get("branch", "")
    changed = [f for f in ctx.services.gitlab.changed_files(mr["id"]) if f.endswith(_CXX)]
    if not changed:
        raise SkipItem(f"{mr['id']}: нет C++ файлов для форматирования")
    wt = (
        git.worktree_at_branch(
            mr["project"],
            branch,
            mr.get("target", "master"),
            name=f"lint-{mr['id'].split('!')[-1]}",
        )
        if git
        else None
    )
    if not wt:
        raise SkipItem(f"{mr['id']}: нет worktree для lint-фикса")
    with git.temporary(wt):
        ver = _pinned_cf_version(wt.path)
        if not ver:
            raise SkipItem(
                f"{mr['id']}: нет пина clang-format в .pre-commit-config.yaml (версия ≠CI), к человеку"
            )
        cf = _clang_format_bin(ver, ctx.log)
        if not cf:
            raise SkipItem(
                f"{mr['id']}: не удалось получить clang-format=={ver} (версия ≠CI), к человеку"
            )
        present = [
            f for f in changed if os.path.isfile(os.path.join(wt.path, f))
        ]  # changed_files видит и удалённые
        if not present:
            raise SkipItem(f"{mr['id']}: изменённых C++ файлов нет на диске (все удалены?)")
        r = subprocess.run(
            [cf, "-i", *present], cwd=wt.path, capture_output=True, text=True, timeout=600
        )
        if r.returncode != 0:
            raise SkipItem(f"{mr['id']}: clang-format упал ({r.stderr.strip()[:120]}), к человеку")
        files = git.commit_all(wt, "style: apply clang-format")
        if not files:
            raise SkipItem(
                f"{mr['id']}: clang-format v{ver} ничего не изменил (линт не воспроизвёлся)"
            )
        pushed = ctx.acting("push lint fix", f"{mr['id']} ({branch})")
        if pushed and not git.push_with_lease(wt, branch):
            raise SkipItem(f"{mr['id']}: push lint-фикса упал")
        ctx.ledger.audit(
            "fix_pipeline.lint_fix",
            mr["id"],
            "ok" if pushed else "dry",
            ",".join(files)[:80],
            run_id=ctx.run_id,
        )
        return files


@registry.agent("fix_pipeline.select")
def select_mrs(ctx, _params):
    gl = ctx.services.gitlab
    projects = ctx.settings.get("review.projects", [])
    targeted = bool(
        getattr(gl, "targets", None)
    )  # явный --mr: чиним и чужой MR (не требуем авторства)
    cands = [
        m
        for m in gl.open_mrs(projects or None)
        if (targeted or m.get("mine"))
        and (gl.is_behind(m["id"]) or gl.ci(m["id"])["status"] == "failed")
    ]
    ctx.log.info(f"MR к доводке: {len(cands)}")
    return cands


@registry.agent("fix_pipeline.one_mr")
def fix_pipeline_one(ctx, mr):
    gl = ctx.services.gitlab
    actions: list[str] = []
    diagnose_steps = 0

    # 1. rebase — ТОЛЬКО по явному запросу (тулза fix_pipeline rebase=true): «почини
    #    пайплайн» ≠ «ребейзи» — пайплайн крутится и в конфликте, а ребейз без просьбы
    #    закапывает агента в чужие конфликты (инцидент !2841, 2026-11-07).
    if mr.get("rebase") and gl.is_behind(mr["id"]) and not mr.get("has_conflicts"):
        rb = ctx.acting("rebase", mr["id"])
        if rb:
            gl.rebase(mr["id"])
        actions.append("rebase")
        ctx.ledger.audit(
            "fix_pipeline.rebase", mr["id"], "ok" if rb else "dry", "", run_id=ctx.run_id
        )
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
        ctx.ledger.audit(
            "fix_pipeline.retry", mr["id"], "ok" if rt else "dry", "infra flake", run_id=ctx.run_id
        )
        return {"mr": mr["id"], "actions": actions, "diagnose_steps": 0, "pushed": False}

    # Дедуп по head-sha — но не навсегда, а на cooldown (fix_pipeline.retry_after, 4ч по
    # умолчанию): проваленная попытка (кодер, туннель, сборка) не должна сжигать head
    # до нового push — иначе транзиентный сбой (лёгший туннель qwen) блокирует MR на дни.
    # Помечаем ДО попытки (live): застрявший MR не зациклит пуши внутри cooldown.
    tag = f"{mr['id']}@{mr.get('sha', '')}"
    if not ctx.dry_run:
        cooldown = ctx.settings.get("fix_pipeline.retry_after", 4 * 3600)
        age = ctx.ledger.age("fp_push", tag)
        if age is not None and age < cooldown:
            raise SkipItem(
                f"{mr['id']}: этот head уже пробовали фиксить "
                f"{int(age // 60)} мин назад — жду новый push"
            )
        ctx.ledger.mark("fp_push", tag)

    if ci.get("kind") == "lint":
        # линт (clang-format) → детерминированный формат-фикс, БЕЗ LLM
        changed = _lint_fix(ctx, mr)
        actions.append("lint-fix")
        _note(ctx, mr, "lint-fix", f"{mr['id']}: {', '.join(changed)}" if changed else mr["id"])
        return {
            "mr": mr["id"],
            "actions": actions,
            "diagnose_steps": 0,
            "pushed": not ctx.dry_run,
            "files": changed,
        }

    # код-поломка → ход кодера в сессии задачи (диагноз и правка одним ходом); блокировка репы.
    # Конфликт с target НЕ блокирует: CI гоняет на head ветки.
    with repo_lock(lockdir(ctx), mr["project"]):
        return _code_fix(ctx, mr, actions)


def _code_fix(ctx, mr, actions):
    gl, git = ctx.services.gitlab, ctx.services.git
    wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
    if not wt:
        raise SkipItem(f"{mr['id']}: не удалось подготовить чекаут для фикса")
    raw = gl.trace(mr["id"]) or ""
    # цельный трейс не влазит в окно — отфильтрованные строки ошибок.
    trace = trace_errors(raw) if raw else "(трейс пуст)"
    key = session_key(mr)  # свой MR → сессия задачи; чужой (--mr) → своя по MR
    sid, prefix = open_task_session(ctx, key, parent_ticket(mr), mr, "pipeline-ctx")
    coder_msg = (
        prefix
        + prompts.CODER_FIX_CI
        + "\n\n"
        + coder_preamble(
            ctx.services.usecase_runbooks.get("fix_pipeline"),
            ctx.services.runbooks.get(mr["project"]),
        )
        + FIX_CI_TURN.format(
            mr=mr["id"],
            sha=mr.get("sha", "")[:8],
            trace=trace,
            repo_dir=repo_dir(ctx, wt.path),
        )
    )
    final, sid = coder_turn(ctx, coder_msg, key=key, sid=sid, repo_path=wt.path, tag="pipeline")
    if sid:
        ctx.ledger.audit("fix_pipeline.opencode", mr["id"], "ok", sid, run_id=ctx.run_id)
    diagnosis = (final or "").strip()
    files = git.commit_all(wt, _fix_msg(diagnosis))  # opencode не коммитит — коммитим сами
    if not files:
        ctx.log.warn(f"{mr['id']}: кодер не дал правок — {final[:160]}")
        raise SkipItem(f"{mr['id']}: фикс не озеленил")
    if not build_ok(ctx.settings, mr["project"], wt.path, ctx.log):
        raise SkipItem(f"{mr['id']}: сборка красная — фикс не пушу")

    pushed = False
    if ctx.acting("push branch", mr["id"]):
        if not git.push_with_lease(wt, mr.get("branch", "")):
            raise SkipItem(f"{mr['id']}: push фикса не удался")
        pushed = True
        mark_seen(ctx, key, mr["id"], git.rev_parse(wt.path, "HEAD"))
    actions.append("code-fix")
    ctx.ledger.audit(
        "fix_pipeline.code_fix",
        mr["id"],
        "ok" if pushed else "dry",
        diagnosis[:60],
        run_id=ctx.run_id,
    )
    _note(ctx, mr, "code-fix", diagnosis[:200])
    return {
        "mr": mr["id"],
        "actions": actions,
        "diagnose_steps": 0,
        "pushed": pushed,
        "files": files,
    }


@registry.agent("fix_pipeline.report")
def report(ctx, results):
    results = [r for r in results if r]
    acts = [a for r in results for a in r["actions"]]
    diag = sum(r["diagnose_steps"] for r in results)
    ctx.log.info(
        f"fix-pipeline готово: MR={len(results)} " f"actions={acts} diagnose_tool_calls={diag}"
    )
    return {"mrs": len(results), "actions": acts, "diagnose_steps": diag, "details": results}


fix_pipeline = registry.pipeline(
    "fix_pipeline",
    [
        Produce(lambda ctx: None),
        select_mrs,
        Limit(lambda ctx: ctx.settings.get("review.max_mrs_per_run", 3)),
        ForEach(fix_pipeline_one, on_error="collect"),
        report,
    ],
)
