"""clang-format по пину репы и lint-фикс ветки MR (вынесено из fix_pipeline, план: архитектура d)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys

from ...core.errors import SkipItem
from .. import work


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

    def _wheel_bin():
        # бинарь из самого wheel (clang_format/data/bin): ~/.local/bin/clang-format бывает битым симлинком —
        # в контейнере он смотрел на pipx хоста (/home/gmktec/.local/share/pipx/…), navigation!254 ушёл к человеку
        try:
            import importlib

            mod = importlib.import_module("clang_format")
            importlib.reload(mod)
            return os.path.join(os.path.dirname(mod.__file__), "data", "bin", "clang-format")
        except Exception:  # noqa: BLE001
            return ""

    cand = os.path.expanduser("~/.local/bin/clang-format")
    for c in (cand, shutil.which("clang-format") or "", _wheel_bin()):
        if _match(c):
            return c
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
    for c in (cand, _wheel_bin()):
        if _match(c):
            return c
    return ""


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
