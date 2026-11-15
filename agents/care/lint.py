"""clang-format по пину репы и lint-фикс ветки MR (вынесено из fix_pipeline, план: архитектура d)."""

from __future__ import annotations

import os
import subprocess

from ...core.errors import SkipItem
from ...services.clang_format import CXX as _CXX, binary as _clang_format_bin, pinned_version as _pinned_cf_version  # noqa: F401
from .. import work


def _lint_fix(ctx, mr) -> list[str]:
    """Под repo_lock, как остальные шаги (ревью кода, M8): worktree add и fetch в базовом клоне .orc/<репа>
    вне лока гонялись с checkout/clean соседних джоб за index.lock и ref-lock."""
    from ..taskctx import lockdir
    from ...services.repo import repo_lock

    with repo_lock(lockdir(ctx), mr["project"]):
        return _lint_fix_locked(ctx, mr)


def _lint_fix_locked(ctx, mr) -> list[str]:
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
        files = work.commit(ctx, wt, "style: apply clang-format")
        if not files:
            raise SkipItem(
                f"{mr['id']}: clang-format v{ver} ничего не изменил (линт не воспроизвёлся)"
            )
        res = work.push(ctx, mr, wt, "push lint fix", ref=f"{mr['id']} ({branch})")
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
