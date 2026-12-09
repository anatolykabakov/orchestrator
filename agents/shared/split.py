"""inbox/split — разделить мой MR по просьбе ревьюера («резать: MR-A — …, MR-B — …», replay!73).

Что выносить, решает триаж (вердикт split: пути/глобы, заголовок и описание новой части). Дальше — код, без
модели. H — голова MR, M — merge-base с целевой веткой, B — изменённые MR файлы под глобами.
- A (этот MR): H + коммит «B-файлы — как в M». Не собирается — ничего не пушим, тред мне.
- новая часть, раздельно: M + коммит «B-файлы — как в H», MR в целевую ветку. Только если собирается сама.
- иначе поверх: A + коммит «B-файлы — как в H», MR в ветку A (после вливания A GitLab перецелит его сам).
  Не просто H: H — предок A, и после вливания A изменения B в нём бы потерялись.
Порядок: обе сборки до пуша → push новой ветки → MR → push A (с lease). Ответ в тред и уведомление — в gitlab.py.
"""

from __future__ import annotations

import fnmatch
import subprocess

from orchestrator.core.services.vcs.repo import build_ok, git_authurl, git_net, last_build_log, push_branch, stage_all
from orchestrator.agents.shared import land
from orchestrator.agents.shared.session import session_key
from orchestrator.core.services.vcs.repo import git as run_git

SPLIT = "split"


def _g(wt: str, *a: str) -> subprocess.CompletedProcess:
    return run_git(wt, *a)


def _out(wt: str, *a: str) -> str:
    return _g(wt, *a).stdout.strip()


def state_key(mr) -> str:
    return f"split.{mr['id']}"


def pick(files: list[str], globs: list[str]) -> list[str]:
    """Файлы под глобами: `dir/` и `dir/**` — всё под каталогом, иначе fnmatch по пути или имени."""

    def hit(f: str, g: str) -> bool:
        g = g.strip().lstrip("./")
        if not g:
            return False
        base = g[:-3] if g.endswith("/**") else g.rstrip("/")
        return (
            f == base or f.startswith(base + "/") or fnmatch.fnmatch(f, g) or fnmatch.fnmatch(f.rsplit("/", 1)[-1], g)
        )

    return [f for f in files if any(hit(f, g) for g in globs)]


def _take(wt: str, files: list[str], ref: str) -> None:
    """Файлы рабочего дерева — как в ref; файла в ref нет — удалить."""
    present = set(_out(wt, "ls-tree", "-r", "--name-only", ref, "--", *files).splitlines())
    have = [f for f in files if f in present]
    gone = [f for f in files if f not in present]
    if have:
        _g(wt, "checkout", ref, "--", *have)
    if gone:
        _g(wt, "rm", "-q", "--ignore-unmatch", "--", *gone)


def _commit_on(wt: str, base: str, files: list[str], take_from: str, msg: str) -> str:
    """Отдельный коммит на base: files как в take_from. → sha ('' — изменений нет)."""
    _g(wt, "checkout", "-q", "--detach", base)
    _take(wt, files, take_from)  # checkout <ref> -- и rm сразу в индексе
    if not _out(wt, "diff", "--cached", "--name-only"):
        return ""
    _g(wt, "commit", "-q", "--no-verify", "-m", msg)
    return _out(wt, "rev-parse", "HEAD")


def run(ctx, mr, wt, v: dict, fixer=None) -> dict:
    """fixer(files, log) → bool — ход кодера: A без вынесенных файлов красная (общий CMakeLists, регистрация нод
    ссылаются на них, replay!73) — поправить остальное, не возвращая вынесенное; одна попытка.
    → {"ok": bool, "why": str, "mr": новый MR, "mode": "раздельно"|"поверх", "files": [..], "sha": A}."""
    gl = ctx.services.gitlab
    path, branch, target = wt.path, mr.get("branch", ""), mr.get("target") or gl.default_branch(mr["project"])
    prev = ctx.ledger.get_state(state_key(mr), "")
    if prev:
        return {"ok": False, "why": f"MR уже делили (вынесено в {prev}) — повторно не режу"}
    remote = git_authurl(gl, mr["project"]) or "origin"
    git_net(["git", "-C", path, "fetch", remote, f"+refs/heads/{target}:refs/remotes/origin/{target}"], log=ctx.log)
    head = _out(path, "rev-parse", "HEAD")
    base = _out(path, "merge-base", f"origin/{target}", head)
    if not base:
        return {"ok": False, "why": f"нет merge-base с {target}"}
    changed = _out(path, "diff", "--name-only", "--no-renames", base, head).splitlines()
    files = pick(changed, v.get("paths") or [])
    if not files:
        return {"ok": False, "why": "под указанные пути не попал ни один файл MR"}
    if len(files) == len(changed):
        return {"ok": False, "why": "под пути попал весь MR — резать нечего"}
    title = v.get("title") or f"{mr.get('title', '')} (часть 2)"
    new_branch = branch + "-split"
    if _out(path, "ls-remote", "--heads", remote, new_branch):
        return {"ok": False, "why": f"ветка {new_branch} уже есть"}
    res = {"files": files}
    try:
        a_sha = _commit_on(path, head, files, base, f"split: {title} — вынесено в отдельный MR")
        if not a_sha:
            return {**res, "ok": False, "why": "вынесенные файлы не отличаются от целевой ветки"}
        if not build_ok(ctx.settings, mr["project"], path, ctx.log, require=True):
            if not fixer or not fixer(files, last_build_log(mr["project"])[-4000:]):
                return {**res, "ok": False, "why": "без вынесенной части MR не собирается"}
            _take(path, files, base)  # кодер вернул вынесенное — снова убрать
            stage_all(path)
            _g(path, "commit", "-q", "--amend", "--no-edit", "--no-verify")
            a_sha = _out(path, "rev-parse", "HEAD")
            if not build_ok(ctx.settings, mr["project"], path, ctx.log, require=True):
                return {**res, "ok": False, "why": "без вынесенной части MR не собирается и после правки общих файлов"}
        moved = _out(path, "diff", "--name-only", "--no-renames", a_sha, head).splitlines()  # + общие файлы
        res["files"] = moved
        b_sha = _commit_on(path, base, moved, head, title)
        mode, b_target = "раздельно", target
        if not b_sha or not build_ok(ctx.settings, mr["project"], path, ctx.log, require=True):
            b_sha = _commit_on(path, a_sha, moved, head, title)
            mode, b_target = "поверх", branch
        if ctx.dry_run:
            ctx.log.info(f"[dry] split {mr['id']}: {mode}, {len(files)} файлов → {new_branch}")
            return {**res, "ok": True, "mode": mode, "mr": "", "sha": a_sha[:12], "dry": True}
        _g(path, "checkout", "-q", "--detach", b_sha)
        ok = ctx.effect(
            "push branch",
            mr["id"],
            lambda: push_branch(path, new_branch, ctx.log, remote=remote),
            audit="git.push",
            audit_target=mr["project"],
            detail=lambda ok: f"{new_branch} ({mode})" if ok else f"{new_branch}: push не удался",
        )
        if not ok:
            return {**res, "ok": False, "why": "push новой ветки не удался"}
        land.remember_push(ctx, b_sha)
        body = f"Вынесено из !{mr['id'].rsplit('!', 1)[-1]} по ревью.\n\n{v.get('body', '')}".strip() + (
            "" if mode == "раздельно" else f"\n\nПоверх !{mr['id'].rsplit('!', 1)[-1]}: вливать после него."
        )
        new_mr = gl.create_mr(mr["project"], new_branch, b_target, "Draft: " + title, body) or ""
        if not new_mr:
            return {**res, "ok": False, "why": f"ветка {new_branch} запушена, MR не создался"}
        ctx.ledger.set_state(state_key(mr), new_mr)
        _g(path, "checkout", "-q", "-B", branch, a_sha)
        pushed = land.push(ctx, mr, wt, "push split", seen=session_key(mr))
        if not pushed:
            return {**res, "ok": False, "mr": new_mr, "why": f"{new_mr} создан, но push урезанного MR не прошёл"}
        return {**res, "ok": True, "mode": mode, "mr": new_mr, "sha": a_sha[:12]}
    finally:
        if _out(path, "rev-parse", "--abbrev-ref", "HEAD") != branch:  # не дошли до A — ветка MR как была
            _g(path, "reset", "-q", "--hard")
            _g(path, "checkout", "-q", "-B", branch, head)
