"""clang-format по пину репы + pre-commit репы и lint-фикс ветки MR (вынесено из fix_pipeline, план: архитектура d)."""

from __future__ import annotations

import os
import subprocess

from orchestrator.core.errors import SkipItem
from orchestrator.core.services.vcs.clang_format import CXX as _CXX, formatter  # noqa: F401
from orchestrator.agents.shared import land


def _lint_fix(ctx, mr) -> list[str]:
    """Под repo_lock, как остальные шаги (ревью кода, M8): worktree add и fetch в базовом клоне .orc/<репа>
    вне лока гонялись с checkout/clean соседних джоб за index.lock и ref-lock."""
    from orchestrator.agents.shared.session import lockdir
    from orchestrator.core.services.vcs.repo import repo_lock

    with repo_lock(lockdir(ctx), mr["project"]):
        return _lint_fix_locked(ctx, mr)


def _lint_fix_locked(ctx, mr) -> list[str]:
    """Детерминированный clang-format по изменённым C++ файлам MR (БЕЗ LLM), в одноразовом worktree.
    Версия clang-format пинится из .pre-commit-config.yaml (= CI) и гоняется НАПРЯМУЮ — venv-машинерия
    pre-commit на хосте хрупкая (манифест/venv), а голый clang-format из PATH mismatch'ит версию CI.
    """
    git = ctx.services.git
    branch = mr.get("branch", "")
    all_changed = list(ctx.services.gitlab.changed_files(mr["id"]) or [])
    changed = [f for f in all_changed if f.endswith(_CXX)]
    if not all_changed:
        raise SkipItem(f"{mr['id']}: в MR нет изменённых файлов для линта")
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
        ver = "без C++"
        present = [f for f in changed if os.path.isfile(os.path.join(wt.path, f))]  # changed_files видит и удалённые
        if present:
            cf, how = formatter(wt.path, ctx.log)  # пин → wheel той версии; локальный хук → системный, как в CI
            if not cf:
                raise SkipItem(f"{mr['id']}: clang-format как в CI не получить ({how}), к человеку")
            ver = how
            r = subprocess.run([cf, "-i", *present], cwd=wt.path, capture_output=True, text=True, timeout=600)
            if r.returncode != 0:
                raise SkipItem(f"{mr['id']}: clang-format упал ({r.stderr.strip()[:120]}), к человеку")
        # остальные хуки lint CI (pre-commit репы по файлам MR): end-of-file-fixer, trailing-whitespace, black,
        # cmake-format… — clang-format их не видит (replay!73, 20.11: end-of-file-fixer по JSON мини-бега
        # трижды «линт не воспроизвёлся»). Лучшее усилие: нет pre-commit — останется только clang-format
        from orchestrator.core.services.vcs.repo import precommit_fix

        precommit_fix(wt.path, [f for f in all_changed if os.path.isfile(os.path.join(wt.path, f))], ctx.log)
        files = land.commit(ctx, wt, "style: lint CI (clang-format, pre-commit)")
        if not files:
            raise SkipItem(f"{mr['id']}: clang-format ({ver}) и pre-commit ничего не изменили (линт не воспроизвёлся)")
        res = land.push(ctx, mr, wt, "push lint fix", ref=f"{mr['id']} ({branch})")
        pushed = res is not None
        if res is False:
            raise SkipItem(f"{mr['id']}: push lint-фикса упал")
        ctx.ledger.audit(
            "fix_pipeline.lint_fix",
            mr["id"],
            "ok" if pushed else "dry",
            ",".join(files)[:80],
            run_id=ctx.run_id,
        )
        return files
