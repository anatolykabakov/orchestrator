"""Возможность restore: вернуть файл(ы) MR к версии target-ветки — git-операцию делает оркестратор, а не кодер.

30.11 (adcu!3006): «@qwen откати лок файл, сгенерирую его вручную джобой» ушло кодеру как fix, а кодер git-операций
(checkout / commit / push) не делает и lock-файлы не правит — задача вернулась человеку. Откат файла к версии
target — не правка кода: `git checkout origin/<target> -- <пути>`, коммит, обычный push в ветку MR. Lock-файлы
тоже — только по прямой команде владельца (рамка restore_file: от других — с решением владельца).
"""

from __future__ import annotations

import re

from orchestrator.core.services.vcs.repo import git as run_git

_BAD = re.compile(r"(^|/)\.\.(/|$)|^/|^\.git(/|$)")


def parse(arg: str) -> tuple[list[str], str]:
    """«conan/conan.lock» / «a.txt b.txt from master» → (пути, ref или '')."""
    text = (arg or "").strip().strip("`")
    ref = ""
    m = re.search(r"\s+(?:from|из|к|ко)\s+(\S+)\s*$", text)
    if m:
        ref, text = m.group(1).strip("`"), text[: m.start()]
    paths = [p.strip("`'\",") for p in re.split(r"[\s,;]+", text) if p.strip("`'\",")]
    return paths, ref


def check(ctx, c) -> str:
    if not c.owner:
        return "откат файлов к target — только по команде владельца MR"
    if (c.tgt.get("mr") or {}).get("mine") is not True:
        return "в чужом MR файлы не откатываю — это решает автор"
    paths, _ = parse(c.arg)
    if not paths:
        return "не понял, какой файл откатить — назови путь от корня репы"
    bad = [p for p in paths if _BAD.search(p)]
    if bad:
        return f"путь {bad[0]} — вне репы или в .git, не трогаю"
    return ""


def restore_in_thread(ctx, c) -> dict:
    """«restore»: пути MR — как в origin/<target>, коммит и push в ветку MR; итог строкой в ответ."""
    from orchestrator.agents.shared import status

    note = _restore(ctx, c)
    status.say(ctx, c.to, note)
    return {"restore": note}


def _restore(ctx, c) -> str:
    from orchestrator.agents.shared.session import lockdir
    from orchestrator.core.services.vcs.checkout import RepoBusy
    from orchestrator.core.services.vcs.net import git_authurl, push_branch
    from orchestrator.core.services.vcs.repo import ensure_repo, repo_lock

    mr, gl = c.tgt["mr"], ctx.services.gitlab
    paths, ref = parse(c.arg)
    ref = ref or mr.get("target") or (gl.default_branch(mr["project"]))
    branch = mr.get("branch", "")
    try:
        with repo_lock(lockdir(ctx), mr["project"], wait=False):
            wt = ensure_repo(ctx.settings, gl, mr["project"], branch, ctx.log)
            if not wt:
                return f"не откатил: нет чекаута ветки {branch}"
            missing = [p for p in paths if run_git(wt, "cat-file", "-e", f"origin/{ref}:{p}").returncode != 0]
            if missing:
                return f"не откатил: в {ref} нет {', '.join(missing)}"
            r = run_git(wt, "checkout", f"origin/{ref}", "--", *paths)
            if r.returncode != 0:
                return f"не откатил: {(r.stderr or '').strip()[-200:]}"
            if not run_git(wt, "diff", "--cached", "--name-only").stdout.strip():
                return f"{', '.join(paths)} уже как в {ref} — коммитить нечего"
            msg = f"Restore {', '.join(paths)} from {ref}"
            run_git(wt, "commit", "-q", "--no-verify", "-m", msg)
            sha = run_git(wt, "rev-parse", "HEAD").stdout.strip()
            ok = ctx.effect(
                "push branch",
                mr["id"],
                lambda: bool(push_branch(wt, branch, ctx.log, remote=git_authurl(gl, mr["project"]))),
                audit="git.push",
                audit_target=mr["project"],
                detail=lambda ok: f"{branch} → {sha[:12]} ({msg})" if ok else f"{branch}: push не удался",
            )
    except RepoBusy:
        return "репа сейчас занята другой работой демона — повтори команду чуть позже"
    if ok is None:
        return f"dry: откатил бы {', '.join(paths)} к {ref}"
    if not ok:
        return f"откатил {', '.join(paths)} к {ref} локально, но push не прошёл — повтори позже"
    return f"вернул {', '.join(paths)} к версии {ref}: коммит `{sha[:9]}` в {branch}"
