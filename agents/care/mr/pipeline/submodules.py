"""Указатели подмодулей: за MR подмодуля (subfollow) и вернуть откатанные ботом CI (subdrift)."""

from __future__ import annotations

from orchestrator.core.errors import SkipItem
from orchestrator.services.vcs.repo import repo_lock
from orchestrator.agents.taskctx import lockdir, parent_ticket
from orchestrator.agents.care.mr.pipeline.models import Outcome

SUBFOLLOW_S = 1800


def need_subfollow(ctx, gl, mr):
    """Указатели подмодулей, которые MR меняет, — за MR подмодуля (agents/care/mr/subdrift.follow_plan). План — раз в
    SUBFOLLOW_S на head: состояние MR подмодуля меняется без нового head этого MR (подмодуль влили)."""
    import time as _t

    from orchestrator.agents.care.mr import subdrift
    from orchestrator.services.vcs.repo import checkout_path

    key = f"subfollow.checked.{mr['id']}@{mr.get('sha', '')}"
    if _t.time() - float(ctx.ledger.get_state(key, "0") or 0) < SUBFOLLOW_S:
        return []
    paths = subdrift.need(ctx, gl, mr) or []
    plan = []
    if paths:
        from orchestrator.services.vcs.checkout import RepoBusy

        repo = checkout_path(ctx.settings, mr["project"])
        try:  # отбор MR не ждёт чужую сборку: занято — проверим следующим прогоном (без отметки «проверено»)
            with repo_lock(lockdir(ctx), mr["project"], wait=False):
                subdrift._git(repo, "fetch", "-q", "origin", mr.get("branch", ""))
                plan = subdrift.follow_plan(
                    repo,
                    mr.get("branch", ""),
                    mr.get("target") or "master",
                    paths,
                    gl,
                    mr["project"],
                    parent_ticket(mr),
                )
        except RepoBusy:
            return []
    if not ctx.dry_run:
        ctx.ledger.set_state(key, str(_t.time()))
    return plan


def do_subfollow(ctx, gl, mr, plan):
    """Указатели — за MR подмодуля: влит → его merge-коммит, открытый той же задачи ушёл вперёд → его вершина;
    закрыт / осиротел — тебе (сам не меняю)."""
    from orchestrator.agents.care.mr import subdrift
    from orchestrator.services.vcs.repo import checkout_path

    moves = [x for x in plan if x["new"]]
    for x in plan:
        if not x["new"]:
            ctx.report(
                mr,
                f"❗ к тебе: подмодуль {x['path']} указывает на {x['old'][:9]} — {x['why']}; сам не меняю",
                once=f"subfollow:{mr['id']}:{x['path']}:{x['old'][:12]}",
            )
    if not moves:
        return Outcome(mr["id"], "subfollow", pushed=False)
    msg = "Подмодули — за их MR\n\n" + "\n".join(
        f"- {x['path']} → {x['new'][:9]} (было {x['old'][:9]}): {x['why']}" for x in moves
    )
    if ctx.dry_run:
        ctx.log.info(f"[dry] {mr['id']}: {msg}")
        return Outcome(mr["id"], "subfollow", pushed=False)
    with repo_lock(lockdir(ctx), mr["project"]):
        sha = subdrift.commit_pointers(
            checkout_path(ctx.settings, mr["project"]),
            mr.get("branch", ""),
            [(x["path"], x["new"]) for x in moves],
            msg,
        )
    ctx.ledger.audit(
        "git.push", mr["project"], "ok", f"{mr.get('branch', '')} → {sha[:12]} (подмодули)", run_id=ctx.run_id
    )
    ctx.report(mr, "; ".join(f"{x['path']} → {x['new'][:9]} ({x['why']})" for x in moves) + f" — коммит {sha[:9]}")
    return Outcome(mr["id"], "subfollow", pushed=True)


def need_subdrift(ctx, gl, mr):
    from orchestrator.agents.care.mr import subdrift

    key = f"{mr['id']}@{mr.get('sha', '')}"
    # на этот head уже проверяли (сделали или чисто) — без /changes (полный дифф) каждый отбор (ревью 26.11)
    if ctx.ledger.done("subdrift", key) or ctx.ledger.done("subdrift_clean", key):
        return []
    paths = subdrift.need(ctx, gl, mr) or []
    if not paths and not ctx.dry_run:
        ctx.ledger.mark("subdrift_clean", key)
    return paths


def do_subdrift(ctx, gl, mr, paths):
    """Указатель подмодуля в MR откатил бот CI (lint-коммит) — вернуть кодом и запушить (agents/care/subdrift)."""
    from orchestrator.services.vcs.repo import checkout_path
    from orchestrator.agents.care.mr import subdrift

    if not ctx.dry_run:  # на этот head — один раз, чем бы ни кончилось
        ctx.ledger.mark("subdrift", f"{mr['id']}@{mr.get('sha', '')}")
    with repo_lock(lockdir(ctx), mr["project"]):
        repo = checkout_path(ctx.settings, mr["project"])

        def rollback(path, new, old):  # указатель бота — откат назад: new — предок old в репе подмодуля
            sub = subdrift.sub_project(repo, f"origin/{mr.get('branch', '')}", path, mr["project"])
            try:
                return bool(sub and new and new != old and gl.is_ancestor(sub, new, old))
            except Exception:  # noqa: BLE001 — не проверить: не трогаем
                return False

        fixed, sha = subdrift.restore(
            repo, mr.get("branch", ""), mr.get("target") or "master", paths, dry=ctx.dry_run, rollback=rollback
        )
    if not fixed:
        mixed = subdrift.bot_touched(
            checkout_path(ctx.settings, mr["project"]), mr.get("branch", ""), mr.get("target") or "master", paths
        )
        if not mixed:  # указатель двигали только люди/задача — намеренно, бот не откатывал: молчим
            raise SkipItem(f"{mr['id']}: указатели подмодулей ({', '.join(paths)}) сдвинуты намеренно — не трогаю")
        paths = mixed
        # 22.11 (ревью сессий ADAS-55324): MR молча пропускался, а кодер правкой файлов gitlink вернуть не может
        ctx.report(
            mr,
            f"❗ к тебе: указатель подмодуля ({', '.join(paths)}) в MR сдвинут не только ботом CI — сам не возвращаю; "
            "вернуть: `git update-index --cacheinfo 160000,<sha>,<путь>` и коммит, или подтвердить новый указатель",
            once=f"subdrift:{mr['id']}:{mr.get('sha', '')}",
        )
        raise SkipItem(f"{mr['id']}: указатели подмодулей ({', '.join(paths)}) менял не только бот CI — не трогаю")
    ctx.report(
        mr,
        f"вернул указатели подмодулей, откатанные коммитом CI: {', '.join(fixed)}" + (f" ({sha[:9]})" if sha else ""),
    )
    return Outcome(mr["id"], "subdrift", pushed=bool(sha))
