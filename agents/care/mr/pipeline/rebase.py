"""Отстал от target: нужен ли ребейз и сам ребейз — серверный, локальный с lockfile'ами или merge (pipeline/merge)."""

from __future__ import annotations

from orchestrator.core.errors import SkipItem
from orchestrator.services.vcs.repo import discard, repo_lock
from orchestrator.agents import work
from orchestrator.agents.taskctx import lockdir, session_key
from orchestrator.agents.care.mr.pipeline.merge import TRIED, merge_resolve
from orchestrator.agents.care.mr.pipeline.models import Outcome
from orchestrator.agents.care.mr.pipeline.report import journal, to_human


def _awaited(ctx, mr) -> str:
    """Отложенный шаг задачи ждёт сборку пакета из этого MR (open_items: build, src=task, ref «пакет@проект»)
    → тикет; нет — ''."""
    from orchestrator.services import units
    from orchestrator.agents.care.tickets import open_items as OI

    unit = units.unit(mr)
    if unit.startswith("mr:"):
        return ""
    for p in OI.open_list(ctx.ledger, unit):
        if p["kind"] == "build" and p.get("src") == "task" and p["ref"].partition("@")[2] == mr.get("project"):
            return unit
    return ""


def rebase_needed(ctx, gl, mr) -> str:
    """Отстал от target — ребейзим не всегда: каждый ребейз — новый CI и сборка (~25 мин). Нужен, если
    конфликт, CI красный, GitLab требует ребейз для мержа (need_rebase) или fix_pipeline.rebase=always.
    → причина или ''."""
    if not gl.is_behind(mr["id"]):
        return ""
    waits = _awaited(ctx, mr)
    if waits:
        # 04.12 ADAS-52487: слияние master в tsr!82/tlr!61 дало новый head — сборка, которой ждал шаг adcu, устарела,
        # шаг ждал второй раз. Пока потребитель не сел — target не вливаем: CI MR идёт по своему head, мерж подождёт
        ctx.log.info(f"{mr['id']}: отстал от target, но {waits} ждёт его сборку — слияние после посадки")
        return ""
    if ctx.settings.get("fix_pipeline.rebase", "needed") == "always":
        return "отстал"
    if mr.get("has_conflicts"):
        return "конфликт с target"
    if mr.get("merge_status") == "need_rebase":
        return "GitLab требует ребейз для мержа"
    ci = gl.ci(mr["id"])
    if ci["status"] == "failed":
        # 26.11 (ревью сессий navigation!430): три ребейза за ночь при «падает у всех — static_analysis» — каждый
        # ребейз ~25 мин CI без шанса на зелёный. Все красные джобы красные и у других MR — ребейз не поможет
        failed = ci.get("failed") or []
        if failed and not ci.get("net"):
            from orchestrator.agents.care.mr.scenarios import failing_elsewhere

            need = int(ctx.settings.get("scenarios.common_min", 2))
            try:
                shared = {n for n, refs in failing_elsewhere(ctx, gl, mr, failed).items() if len(refs) >= need}
            except Exception:  # noqa: BLE001 — нет данных о других MR: решаем как раньше
                shared = set()
            if shared and set(failed) <= shared:
                return ""
        return "CI красный"
    return ""


def do_rebase(ctx, gl, mr, why):
    """Отстал от target и ребейз нужен (rebase_needed). Без конфликтов — серверный (GitLab API);
    конфликт в lockfile — локально, механическое слияние; конфликт в коде — merge target в ветку,
    конфликты разрешает модель (автор MR), затем build-gate; не вышло — к человеку."""
    ctx.log.info(f"{mr['id']}: ребейз — {why}")
    from orchestrator.core.slots import session_chain

    # порядок локов везде «сессия → репа» (как в gitlab-comments и task): иначе взаимная блокировка
    # (аудит ponytail 15.11: fix-pipeline держал репу и ждал сессию, gitlab-comments — наоборот)
    with session_chain(session_key(mr), lockdir(ctx)), repo_lock(lockdir(ctx), mr["project"]):
        done, note = rebase_branch(ctx, mr)
    if not done and note.startswith(TRIED):
        # пару head уже пробовали (итог — к человеку раньше): не пишем в журнал/канал каждые 20 мин
        # (14–15.11: 78 записей «уже пробовали N мин назад» по !2841 и !254) — пропуск до нового push
        raise SkipItem(f"{mr['id']}: {note}")
    ctx.ledger.audit(
        "fix_pipeline.rebase",
        mr["id"],
        "ok" if done and not ctx.dry_run else ("dry" if done else "human"),
        note[:80],
        run_id=ctx.run_id,
    )
    journal(ctx, mr, "rebase", f"{mr['id']}: {note}")
    if not done:
        to_human(ctx, mr, f"ребейз на {mr.get('target') or 'target'} не вышел — {note}")
    ctx.report(mr, f"{'слил' if note.startswith('merge') else 'ребейз'}: {note}, push")
    return Outcome(mr["id"], "merge" if note.startswith("merge") else "rebase", pushed=not ctx.dry_run)


def rebase_branch(ctx, mr) -> tuple[bool, str]:
    """→ (сделан, что). Без конфликтов — GitLab API; конфликт — локально с lockfile-слиянием и
    push --force-with-lease на fetched-sha (чужой пуш не затираем). dry — локально и откат."""
    gl, git = ctx.services.gitlab, ctx.services.git
    target = mr.get("target") or gl.default_branch(mr["project"])
    if not mr.get("has_conflicts"):
        if ctx.dry_run:
            ctx.acting("rebase (GitLab API)", mr["id"])
            return True, f"серверный rebase на {target}"
        err = ctx.effect(
            "rebase (GitLab API)",
            mr["id"],
            lambda: gl.rebase(mr["id"]) or "",
            audit="fix_pipeline.server_rebase",
            detail=lambda e: e[:200] if e else "ok",
        )
        if not err:
            return True, f"серверный rebase на {target}"
        # merge без конфликта, а ребейз по коммитам — с конфликтом: дальше локально (как при has_conflicts)
        ctx.log.info(f"{mr['id']}: серверный rebase не прошёл ({err[:120]}) — локально")
    wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
    if not wt:
        return False, "нет чекаута для локального rebase"
    tsha = git.fetch_ref(wt, target)
    if not tsha:
        return False, f"не зафетчился {target}"
    ok, note = git.rebase_onto(wt, tsha)
    if ok and note.startswith("0 коммит"):  # после ребейза ветка = target: изменений MR не осталось
        discard(wt.path, wt.remote_sha)
        return False, "после rebase в ветке не осталось коммитов — не пушу"
    if not ok:
        # и код, и несливающийся построчно lockfile — в merge: там lockfile берётся стороной MR и
        # перегенерируется lock-update, код разрешает модель
        if note.startswith(("конфликт не в lockfile", "lockfile не сливается")) and ctx.settings.get(
            "fix_pipeline.resolve_conflicts", True
        ):
            return merge_resolve(ctx, mr, wt, target, tsha, note)
        return False, note
    ctx.log.info(f"{mr['id']}: локальный rebase — {note}")
    res = work.push(ctx, mr, wt, "push rebased branch")
    if res is None:
        discard(wt.path, wt.remote_sha)
        return True, f"локальный rebase (dry): {note}"
    if not res:
        return False, "push с lease отклонён (ветку двигали?)"
    return True, f"локальный rebase: {note}"
