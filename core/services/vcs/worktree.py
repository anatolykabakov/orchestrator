"""Рабочее дерево клона: stage_all без чужих untracked, discard, патч правки (save/dry)."""

from __future__ import annotations

import os
from orchestrator import paths
from orchestrator.core.services.vcs.run import _run, run_git

_FOREIGN = "orc-foreign-untracked"  # внутри .git: в git status не виден, info/exclude не трогаем


def _gitdir(wt: str) -> str:
    return _run(["git", "-C", wt, "rev-parse", "--absolute-git-dir"]).stdout.strip()


def remember_foreign(wt: str) -> list[str]:
    """Неотслеживаемое, что уже лежит в общем чекауте (чужие каталоги, вложенные репы, worktree
    Claude) — запомнить, чтобы `stage_all` не закоммитил его вместе с нашей правкой."""
    out = _run(["git", "-C", wt, "ls-files", "--others", "--exclude-standard", "--directory"]).stdout
    paths = [ln for ln in out.splitlines() if ln.strip()]
    gd = _gitdir(wt)
    if gd:
        with open(os.path.join(gd, _FOREIGN), "w", encoding="utf-8") as f:
            f.write("\n".join(paths))
    return paths


def stage_all(wt: str) -> None:
    """`git add -A` без чужого неотслеживаемого (см. remember_foreign): наши новые файлы — в индекс,
    то, что лежало в чекауте до нас, git даже не открывает (pathspec :(exclude) — вложенные репы и
    чужие worktree не ломают add)."""
    gd = _gitdir(wt)
    path = os.path.join(gd, _FOREIGN) if gd else ""
    foreign = []
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            foreign = [ln.rstrip("/") for ln in f.read().splitlines() if ln.strip()]
    # ссылки на подмодули правкой не меняем: кодер их не трогает, а грязный подмодуль от прошлого MR
    # иначе уезжает в коммит (adcu !2841: atom_addon переставлен на коммит !2875)
    subs = (
        [
            ln.split(" ", 1)[1]
            for ln in _run(
                ["git", "-C", wt, "config", "-f", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$"]
            ).stdout.splitlines()
            if " " in ln
        ]
        if os.path.exists(os.path.join(wt, ".gitmodules"))
        else []
    )
    _run(["git", "-C", wt, "add", "-A", "--", ".", *(f":(exclude){p}" for p in foreign + subs)])


def reset_submodules(wt: str) -> None:
    """Подмодули — в точности на коммиты, записанные в HEAD: снять их правки и неотслеживаемое и
    переключить. Вызывается после каждого отката рабочего дерева: `reset --hard` основной репы
    подмодули не трогает (adcu !2875 → !2819: чужой atom_addon с правками кодера в сборке)."""
    if not os.path.exists(os.path.join(wt, ".gitmodules")):
        return
    _run(["git", "-C", wt, "submodule", "foreach", "--recursive", "-q", "git reset -q --hard; git clean -ffdq"])
    _run(["git", "-C", wt, "submodule", "update", "-q", "--init", "--recursive", "-f"])


def discard(wt: str, ref: str = "HEAD") -> None:
    """Откатить рабочее дерево к ref целиком: правки и новые файлы (stage_all, затем reset --hard) и
    подмодули — на коммиты ref. Единственный способ отката правки кодера (раньше — 11 копий, и сброс
    подмодулей приходилось дописывать в каждую)."""
    stage_all(wt)
    _run(["git", "-C", wt, "reset", "-q", "--hard", ref])
    reset_submodules(wt)


def save_patch(wt: str, dest: str) -> None:
    """Правка (с новыми файлами) → патч в dest; чекаут не трогается."""
    stage_all(wt)
    patch = run_git(wt, "diff", "--cached").stdout
    run_git(wt, "reset", "-q")
    with open(dest, "w", encoding="utf-8") as f:
        f.write(patch)


def dry_patch(wt: str, dest: str) -> None:
    """dry: правка → патч в dest, чекаут откатан."""
    stage_all(wt)
    patch = run_git(wt, "diff", "--cached").stdout
    with open(dest, "w", encoding="utf-8") as f:
        f.write(patch)
    discard(wt, "HEAD")
