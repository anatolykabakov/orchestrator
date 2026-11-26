"""Правка по замечанию к MR наката — в исходном MR задачи, и тем же коммитом в ветку MR наката.

MR наката (ветка демона `orc/ride-<версия>-<тикет>`, care/ride_bot) — копия MR задачи на ветке наката. Замечание
к нему, исправленное прямо там, в master не попадёт, а ветки разъедутся (19.11, adcu!2930 ↔ !2918). Поэтому
правка идёт в исходный MR (карточка `ride`: MR adcu работы), а её коммиты cherry-pick'ом — в ветку MR наката.
Конфликт переноса — не переношу, пишу мне.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile

from ...services import units

RIDE_BRANCH = re.compile(r"^orc/ride-(?P<version>\d{4}\.\d+\.\d+)-(?P<unit>[A-Z][A-Z0-9]+-\d+)$")


def _git(path: str, *a) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", path, *a], capture_output=True, text=True)


def source_of(ctx, mr: dict | None) -> dict | None:
    """MR наката демона → исходный MR задачи (MR adcu её работы); не MR наката — None."""
    m = RIDE_BRANCH.match(str((mr or {}).get("branch") or ""))
    if not m:
        return None
    card = units.get(ctx.ledger, m.group("unit"), "ride") or {}
    src = (card.get("work") or {}).get("adcu") or card.get("mr")
    if not src or src.get("id") == mr.get("id"):
        return None
    fresh = ctx.services.gitlab.get_mr(src["id"]) or {}
    return {**src, **fresh, "mine": True}


def port(ctx, ride_mr: dict, before: str, after: str) -> str:
    """Коммиты исходного MR before..after → в ветку MR наката. → '' (перенесено) | причина отказа."""
    from orchestrator.services.vcs.repo import ensure_repo, git_authurl, git_net, push_branch, repo_lock
    from ..taskctx import lockdir

    if not before or not after or before == after:
        return "нечего переносить"
    gl = ctx.services.gitlab
    project = ride_mr.get("project") or ride_mr["id"].rsplit("!", 1)[0]
    branch = ride_mr["branch"]
    with repo_lock(lockdir(ctx), project):  # ensure_repo переключает общий чекаут — только под локом (24.11)
        base = ensure_repo(ctx.settings, gl, project, branch, ctx.log)
        if not base:
            return f"клон {project} не получился"
        remote = git_authurl(gl, project) or "origin"
        f = git_net(["git", "-C", base, "fetch", "-q", remote, "+refs/heads/*:refs/remotes/origin/*"], log=ctx.log)
        if f.returncode != 0:
            return "fetch не прошёл"
        commits = _git(base, "rev-list", "--reverse", "--no-merges", f"{before}..{after}").stdout.split()
        if not commits:
            return "в исходном MR нет новых коммитов"
        with tempfile.TemporaryDirectory(prefix="ride-port.") as tmp:
            wt = os.path.join(tmp, "wt")
            if _git(base, "worktree", "add", "-q", "--detach", wt, f"origin/{branch}").returncode != 0:
                return f"worktree на {branch} не создался"
            try:
                for c in commits:
                    r = _git(
                        wt, "-c", "user.name=orchestrator", "-c", "user.email=orchestrator@atom.team", "cherry-pick", c
                    )
                    if r.returncode != 0:
                        files = _git(wt, "diff", "--name-only", "--diff-filter=U").stdout.split()
                        _git(wt, "cherry-pick", "--abort")
                        return f"конфликт при переносе {c[:9]}: " + ", ".join(files[:6])
                if not push_branch(wt, branch, ctx.log, remote):
                    return f"push в {branch} не прошёл"
            finally:
                _git(base, "worktree", "remove", "--force", wt)
    return ""
