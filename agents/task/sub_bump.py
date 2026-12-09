"""MR в adcu со сдвигом сабмодуля на запушенную правку аддона (накат собирает обе правки одной работой)."""

from __future__ import annotations
import os
from orchestrator.core.services.vcs.repo import ensure_repo, repo_lock
from orchestrator.agents.shared import land
from orchestrator.agents.shared.session import lockdir
from orchestrator.core.services.vcs.repo import git_out as _git
from orchestrator.core.services.vcs.repo import git as run_git


def sub_bump_mr(ctx, repo: str, branch: str, sha: str, key: str, title: str, sub_mr: str = "") -> str:
    """Правка в сабмодуле adcu (atom_addon) — MR в adcu со сдвигом ссылки на запушенный коммит: ветка того же имени
    (есть — коммит поверх, иначе от master), заголовок с ключом — накат собирает обе правки одной работой
    (care/ride/ride_works). 03.12 ADAS-55840: «сделай правки в аддоне, создай мр в адцу» — MR adcu отложен «до
    мержа аддона», в накат проверять было нечего. → id MR adcu или ''."""
    import tempfile
    from urllib.parse import quote

    from orchestrator.agents.ride.ride_pin import PROJECT, sub_paths
    from orchestrator.core.services.vcs.repo import git_authurl, git_net

    path = sub_paths(ctx).get(repo, "") if sha else ""
    if not path:
        return ""
    gl = ctx.services.gitlab
    remote = git_authurl(gl, PROJECT) or "origin"
    with repo_lock(lockdir(ctx), PROJECT):  # ensure_repo переключает общий чекаут — только под локом
        base = ensure_repo(ctx.settings, gl, PROJECT, "master", ctx.log)
        if not base:
            ctx.log.warn(f"{key}: MR adcu для {path} не открыт — клон adcu не получился")
            return ""
        mine = f"refs/orc-sub/{branch}"
        if (
            git_net(
                ["git", "-C", base, "fetch", "-q", remote, "+refs/heads/master:refs/remotes/origin/master"],
                log=ctx.log,
                what="fetch adcu",
            ).returncode
            != 0
        ):
            ctx.log.warn(f"{key}: MR adcu для {path} не открыт — fetch adcu не прошёл")
            return ""
        has = (
            git_net(
                ["git", "-C", base, "fetch", "-q", remote, f"+refs/heads/{branch}:{mine}"],
                log=ctx.log,
                what="fetch adcu branch",
            ).returncode
            == 0
        )
        with tempfile.TemporaryDirectory(prefix="sub-bump.") as tmp:
            wt = os.path.join(tmp, "wt")
            if run_git(base, "worktree", "add", "-q", "--detach", wt, mine if has else "origin/master").returncode:
                return ""
            try:
                cur = (_git(wt, "ls-tree", "HEAD", "--", path).split() + ["", "", ""])[2]
                if cur != sha:
                    run_git(wt, "update-index", "--cacheinfo", f"160000,{sha},{path}")
                    me = ("-c", "user.name=orchestrator", "-c", "user.email=orchestrator@atom.team")
                    msg = f"{key}: {path} → {sha[:8]} ({repo.rsplit('/', 1)[-1]}: {title})"[:250]
                    if run_git(wt, *me, "commit", "--no-verify", "-qm", msg).returncode:
                        return ""
                    ok = ctx.effect(
                        "push branch",
                        f"{PROJECT} ({key})",
                        lambda: git_net(
                            ["git", "-C", wt, "push", "-q", remote, f"HEAD:refs/heads/{branch}"],
                            log=ctx.log,
                            what=f"push adcu {branch}",
                        ).returncode
                        == 0,
                        audit="git.push",
                        audit_target=PROJECT,
                        detail=lambda ok: f"{branch}: {path} → {sha[:12]}" + ("" if ok else " — push не удался"),
                    )
                    if not ok:
                        return ""
                    land.remember_push(ctx, _git(wt, "rev-parse", "HEAD").strip())
            finally:
                run_git(base, "worktree", "remove", "--force", wt)
    got = (
        gl.cli.json(
            "GET",
            f"/api/v4/projects/{gl._enc(PROJECT)}/merge_requests?state=opened&source_branch={quote(branch, safe='')}",
        )
        or []
    )
    if got:
        return f"{PROJECT}!{got[0]['iid']}"
    body = (
        f"Сдвиг сабмодуля `{path}` на правку {sub_mr or repo} (ветка `{branch}`) — чтобы adcu собрался и поехал в "
        f"накат с ней. Новые push задачи в {repo.rsplit('/', 1)[-1]} двигают ссылку здесь же."
    )
    try:
        return gl.create_mr(PROJECT, branch, "master", f"{key}: {title} ({path})"[:250], body) or ""
    except Exception as e:  # noqa: BLE001 — ветка запушена, MR — следующим push задачи
        ctx.log.warn(f"{key}: ветка adcu {branch} запушена, MR не создан ({type(e).__name__}: {str(e)[:160]})")
        return ""
