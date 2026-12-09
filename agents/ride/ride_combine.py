"""Совмещение пакета в накате: пакет X в ветке наката уже пинован другим (не как в master), а моя работа пинует
свою сборку X — собираю X вместе: их коммит + cherry-pick коммитов моего MR, отдельная временная ветка пакета.

18.11: Иван залил в 2026.47.3 navigation@temp (свои правки DA/ACC), работа ADAS-52713 пинует navigation@mr-418 —
пин один, перетирать его нельзя. Слияние веток целиком тянет весь dev (ветка Ивана отстала на 60 коммитов,
конфликты в чужих файлах), а cherry-pick только коммитов MR ложится чисто.

Шаги (задание ride.combine + продвижение на тиках ride_bot):
1. их коммит — из версии пина (`…-g<hash>@…`), репа — из моего MR пакета;
2. временная ветка `temp/ride-<версия наката>-<тикет>-<пакет>` = их коммит + коммиты моего MR (merge-base..head,
   без merge-коммитов); конфликт — не совмещаю, пишу мне;
3. push → пайплайн пакета собирает канал @atom/temp (любая ветка кроме master/dev) → ручную публикацию нажимаю;
4. опубликовано — пин совмещённой сборки заменяет их пин (их коммит — предок, правки не теряются), дальше обычный
   ride_work: lock, «чужое не тронуто», сборка adcu, push. Ни их ветку, ни мой MR это не трогает.
"""

from __future__ import annotations

import os
import re
import tempfile
import time

from orchestrator.core.services import units
from orchestrator.agents.work import queue
from orchestrator.core.services.vcs.repo import git as _git

KIND = "ride.combine"
PUBLISH = ("publish", "cpp_publish")


def plan(ride_cf: str, master_cf: str, work: dict) -> list[dict]:
    """Пакеты работы, которые в ветке наката уже пинованы другим: [{pkg, their, ours, mr}]."""
    from orchestrator.agents.ride.ride_pin import _name, pinned

    ride, master = pinned(ride_cf), pinned(master_cf)
    out = []
    for p in work.get("pkgs") or []:
        for ref in p["refs"]:
            n = _name(ref)
            their = ride.get(n)
            if their and their != master.get(n) and their != ref:
                out.append({"pkg": n, "their": their, "ours": ref, "mr": p["mr"]})
    return out


def ckey(version: str, item: dict) -> str:
    return f"{version}:{item['pkg']}:{item['their']}:{str(item['mr'].get('sha', ''))[:12]}"


def entry(ctx, unit: str, k: str) -> dict:
    return ((units.get(ctx.ledger, unit, "ride") or {}).get("combine") or {}).get(k) or {}


def _save(ctx, unit: str, k: str, ent: dict) -> None:
    card = units.get(ctx.ledger, unit, "ride") or {}
    comb = dict(card.get("combine") or {})
    comb[k] = {**ent, "at": time.time()}
    units.put(ctx.ledger, unit, "ride", {**card, "combine": comb}, dry=ctx.dry_run)


def branch_name(version: str, unit: str, pkg: str) -> str:
    return re.sub(r"[^\w./-]", "-", f"temp/ride-{version}-{unit}-{pkg}")


def queue_combine(ctx, unit: str, post: dict, item: dict) -> int | None:
    return queue.enqueue(ctx, KIND, f"{unit}@{ckey(post['version'], item)}", {"unit": unit, "post": post, "item": item})


@queue.handler(KIND)
def run_combine(ctx, p: dict) -> dict:
    """Их коммит + cherry-pick коммитов моего MR → временная ветка пакета → push (пайплайн соберёт @atom/temp)."""
    from orchestrator.core.services.vcs.repo import ensure_repo, git_authurl, git_net, push_branch, repo_lock
    from orchestrator.agents.shared.session import lockdir

    unit, post, item = p["unit"], p["post"], p["item"]
    k = ckey(post["version"], item)
    mr, gl = item["mr"], ctx.services.gitlab
    project = mr.get("project") or mr["id"].rsplit("!", 1)[0]
    who = f"{item['pkg']}: {item['their']} + {mr['id'].rsplit('/', 1)[-1]}"

    def fail(why: str) -> dict:
        _save(ctx, unit, k, {"status": "failed", "why": why, "project": project})
        ctx.report(unit, f"❗ к тебе: накат {post['version']} — не совместил {who}: {why}", once=f"combine:{k}")
        return {"refused": why}

    from orchestrator.core.services.conan.bump import build_sha

    pin_sha = build_sha(item["their"])
    if not pin_sha:
        return fail("в их пине нет git-хеша (не сборка ветки) — совмещать не из чего")
    branch = branch_name(post["version"], unit, item["pkg"])
    # 24.11 navigation!426: ensure_repo (переключает ветку общего чекаута) шёл ДО repo_lock — совмещение увело клон
    # на dev посреди правки gitlab-comments, кодер увидел чужую ветку («ветка MR не вычекана»). Теперь — под локом
    with repo_lock(lockdir(ctx), project):
        base = ensure_repo(ctx.settings, gl, project, mr.get("target") or "dev", ctx.log)
        if not base:
            return fail(f"клон {project} не получился")
        remote = git_authurl(gl, project) or "origin"
        iid = mr.get("iid") or mr["id"].rsplit("!", 1)[-1]
        f = git_net(
            [
                "git",
                "-C",
                base,
                "fetch",
                "-q",
                remote,
                "+refs/heads/*:refs/remotes/origin/*",
                f"+refs/merge-requests/{iid}/head:refs/orc-ride/mr-{iid}",
            ],
            log=ctx.log,
            what=f"fetch {project}",
        )
        if f.returncode != 0:
            return fail("fetch репы пакета не прошёл")
        their_sha = _git(base, "rev-parse", "--verify", "-q", pin_sha + "^{commit}").stdout.strip()
        if not their_sha:
            return fail(f"коммита {pin_sha} их пина нет ни в одной ветке {project}")
        mref = f"refs/orc-ride/mr-{iid}"
        target = mr.get("target") or "dev"
        mb = _git(base, "merge-base", mref, f"origin/{target}").stdout.strip()
        commits = _git(base, "rev-list", "--reverse", "--no-merges", f"{mb}..{mref}").stdout.split()
        if not commits:
            return fail("в MR нет своих коммитов")
        # их сборка уже содержит мой MR (те же патчи, git cherry «-»): совмещать нечего — их пин и есть совмещение
        # (18.11: Иван собрал navigation regroll = его 4495d66 + navigation!418 сам)
        cherry = _git(base, "cherry", their_sha, mref, mb).stdout.split("\n")
        if commits and all(ln.startswith("-") for ln in cherry if ln.strip()):
            _save(ctx, unit, k, {"status": "published", "ref": item["their"], "project": project, "same": True})
            ctx.report(unit, f"накат {post['version']}: {who} — их сборка уже содержит мой MR, беру её как есть")
            return {"ok": True, "same": True}
        with tempfile.TemporaryDirectory(prefix="ride-combine.") as tmp:
            wt = os.path.join(tmp, "wt")
            if _git(base, "worktree", "add", "-q", "--detach", wt, their_sha).returncode != 0:
                return fail("worktree на их коммите не создался")
            try:
                for c in commits:
                    r = _git(
                        wt, "-c", "user.name=orchestrator", "-c", "user.email=orchestrator@atom.team", "cherry-pick", c
                    )
                    if r.returncode != 0:
                        files = _git(wt, "diff", "--name-only", "--diff-filter=U").stdout.split()
                        _git(wt, "cherry-pick", "--abort")
                        return fail(f"конфликт при переносе {c[:9]}: " + ", ".join(files[:6]))
                # новая ветка из detached HEAD — полным именем ref (иначе git: «You must fully qualify the ref»)
                if not push_branch(wt, f"refs/heads/{branch}", ctx.log, remote):
                    return fail(f"push ветки {branch} не прошёл")
                sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
            finally:
                _git(base, "worktree", "remove", "--force", wt)
    _save(ctx, unit, k, {"status": "pushed", "branch": branch, "sha": sha, "project": project, "their_sha": their_sha})
    ctx.report(unit, f"накат {post['version']}: собираю {who} — ветка {branch} ({sha[:9]}), жду публикации пакета")
    return {"ok": True, "branch": branch, "sha": sha}


def advance(ctx, unit: str, k: str, ent: dict) -> dict:
    """Продвинуть совмещение на тике: ручную публикацию — нажать, опубликовано — ref сборки."""
    if ent.get("status") != "pushed":
        return ent
    gl = ctx.services.gitlab
    project, branch = ent["project"], ent["branch"]
    names = ctx.settings.get("fix_pipeline.publish_jobs", list(PUBLISH)) or list(PUBLISH)
    got = gl.tag_published(project, branch, names)
    if got.get("status") == "success":
        sha7 = ent["sha"][:7]
        refs = [r for r in got.get("refs") or [] if f"-g{sha7}" in r] or got.get("refs") or []
        ent = {**ent, "status": "published", "ref": refs[0]}
        _save(ctx, unit, k, ent)
        return ent
    if got.get("status") == "failed":
        ent = {**ent, "status": "failed", "why": "пайплайн совмещённой сборки упал: публикация не прошла"}
        _save(ctx, unit, k, ent)
        ctx.report(unit, f"❗ к тебе: {ent['why']} ({project} {branch})", once=f"combine-fail:{k}")
        return ent
    from urllib.parse import quote

    enc = gl._enc(project)
    pls = gl.cli.json("GET", f"/api/v4/projects/{enc}/pipelines?ref={quote(branch, safe='')}&per_page=1") or []
    if pls:
        for j in gl._pipeline_jobs(project, pls[0]["id"]):
            if j.get("name") in names and j.get("status") == "manual":
                gl.cli.json("POST", f"/api/v4/projects/{enc}/jobs/{j['id']}/play")
                ctx.log.info(f"ride_combine: {project} {branch} — нажал {j['name']}")
    return ent
