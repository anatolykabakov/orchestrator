"""Красный CI: lock-check → lock-update, общая поломка → сводка, инфра → retry, lint → style-apply / clang-format, код → кодер."""

from __future__ import annotations

import fnmatch

from orchestrator.core.errors import SkipItem
from orchestrator.services.vcs.repo import repo_lock
from orchestrator.agents.care.mr.lint import _lint_fix
from orchestrator.agents.taskctx import lockdir, session_key
from orchestrator.agents.care.mr.pipeline.code_fix import code_fix
from orchestrator.agents.care.mr.pipeline.models import Outcome
from orchestrator.agents.care.mr.pipeline.report import journal, to_human


def need_ci(ctx, gl, mr):
    ci = gl.ci(mr["id"])
    return ci if ci["status"] == "failed" else None


def do_ci(ctx, gl, mr, ci) -> Outcome:
    """Красный CI, по порядку: lock-check → lock-update; та же джоба красная у других MR → сводка мне; инфра →
    перезапуск пайплайна; дальше — одна попытка на head (cooldown) и не больше двух на пайплайн: lint →
    style-apply / clang-format, код → кодер в сессии задачи."""
    lock_failed = [
        f
        for f in ci.get("failed") or []
        if fnmatch.fnmatch(f, ctx.settings.get("fix_pipeline.lock_check_job", "*lock-check*"))
    ]
    if lock_failed:
        return _lock_update(ctx, gl, mr, lock_failed)
    from orchestrator.agents.care.mr.scenarios import common_failure

    # сетевой сбой в джобе (pypi/apt/registry) — перезапуск, даже если у других MR то же самое: сеть общая
    common = "" if ci.get("net") else common_failure(ctx, gl, mr, ci.get("failed") or [])
    if common:  # та же джоба красная у других — не код этого MR: ни кодера, ни перезапусков (сводка — мне)
        return Outcome(mr["id"], "common_failure", why=common)
    if ci.get("kind") == "infra":
        return _retry_pipeline(ctx, gl, mr, ci)
    _claim_head(ctx, mr, ci)
    if ci.get("kind") == "lint":
        return _lint(ctx, gl, mr, ci)
    from orchestrator.core.slots import session_chain

    # код → кодер; конфликт с target не блокирует. Порядок локов «сессия → репа» (см. rebase.do_rebase)
    with session_chain(session_key(mr), lockdir(ctx)), repo_lock(lockdir(ctx), mr["project"]):
        return code_fix(ctx, mr)


def _retry_pipeline(ctx, gl, mr, ci) -> Outcome:
    """Инфра-флейк → перезапуск пайплайна; потолок на head — max_job_retries, дальше к человеку."""
    # потолок на head, как у jobs.do_retry: «инфра» — эвристика по имени джобы, и стабильно падающая
    # cpp_publish/docs перезапускалась каждые 20 мин (аудит ponytail, M4: navigation!403 — 3 раза за 1,5 ч)
    rkey = f"fp_retry_pipeline.{mr['id']}@{mr.get('sha', '')[:12]}"
    tries = int(ctx.ledger.get_state(rkey, "0") or 0)
    if tries >= int(ctx.settings.get("fix_pipeline.max_job_retries", 2)):
        to_human(
            ctx,
            mr,
            f"CI падает и после {tries} перезапусков ({', '.join(ci.get('failed') or [])[:120]}) — " "похоже, не инфра",
        )
    if ctx.effect(
        "retry pipeline",
        mr["id"],
        lambda: gl.retry_pipeline(mr["id"]) or True,
        audit="fix_pipeline.retry",
        detail="infra flake",
    ):
        ctx.ledger.set_state(rkey, str(tries + 1))
    if ctx.dry_run:
        ctx.ledger.audit("fix_pipeline.retry", mr["id"], "dry", "infra flake", run_id=ctx.run_id)
    ctx.report(mr, f"перезапустил пайплайн (инфра: {', '.join(ci.get('failed') or [])[:120]})")
    return Outcome(mr["id"], "retry")


def _claim_head(ctx, mr, ci) -> None:
    """Попытка починки на этот head: уже пробовали за cooldown или две на пайплайн — SkipItem. Метка — ДО попытки."""
    # Дедуп по head-sha на cooldown (fix_pipeline.retry_after, 4ч): проваленная попытка (кодер, туннель,
    # сборка) не сжигает head навсегда, но и не зацикливает пуши. Метка ДО попытки (live).
    if ctx.dry_run:
        return
    tag = f"{mr['id']}@{mr.get('sha', '')}"
    age = ctx.ledger.age("fp_push", tag)
    if age is not None and age < ctx.settings.get("fix_pipeline.retry_after", 4 * 3600):
        raise SkipItem(f"{mr['id']}: этот head уже пробовали фиксить {int(age // 60)} мин назад — жду новый push")
    # 26.11 (ревью сессий !2918, navigation!430): тот же пайплайн и те же джобы — кодер каждые 4 ч приходил
    # к тому же «кода нет» (5 кругов за день). На (head, пайплайн) — не больше 2 попыток, дальше ждём push/CI
    nkey = f"fp_push_n.{tag}@{ci.get('pipeline_id', '')}"
    n = int(ctx.ledger.get_state(nkey, "0") or 0)
    if n >= int(ctx.settings.get("fix_pipeline.max_fix_per_pipeline", 2)):
        raise SkipItem(f"{mr['id']}: на этом пайплайне уже {n} попытки — жду новый push или пайплайн")
    ctx.ledger.set_state(nkey, str(n + 1))
    ctx.ledger.mark("fp_push", tag)


def _lint(ctx, gl, mr, ci) -> Outcome:
    """Линт: кнопка CI style-apply (отформатирует и закоммитит сама), нет её — clang-format через pre-commit и push."""
    # 08.12 adcu!3047: в pre-commit репы clang-format нет («как в CI не получить») — а в CI есть кнопка,
    # которая форматирует и коммитит сама
    pat = ctx.settings.get("fix_pipeline.style_apply_job", "*style-apply*")
    if _ci_fixer(ctx, gl, mr, ci.get("failed") or [], pat, "style-apply", "CI отформатирует и закоммитит"):
        return Outcome(mr["id"], "style-apply")
    changed = _lint_fix(ctx, mr)
    journal(ctx, mr, "lint-fix", f"{mr['id']}: {', '.join(changed)}" if changed else mr["id"])
    ctx.report(mr, f"lint-fix (clang-format, pre-commit): {len(changed)} файл(ов), push")
    return Outcome(mr["id"], "lint-fix", pushed=not ctx.dry_run, files=changed)


def _lock_update(ctx, gl, mr, lock_failed):
    """Упала проверка lockfile → нажать ручную lock-update: CI перегенерирует lock и закоммитит
    (CI Robot), новый пайплайн. Раз на head MR; кнопки нет — к человеку."""
    pat = ctx.settings.get("fix_pipeline.lock_update_job", "*lock-update*")
    if not _ci_fixer(ctx, gl, mr, lock_failed, pat, "lock-update", "CI перегенерирует lock", mark="fp_lockupd"):
        to_human(ctx, mr, f"{', '.join(lock_failed)} упал, а ручной джобы обновления lock нет")
    return Outcome(mr["id"], "lock-update")


def _ci_fixer(ctx, gl, mr, failed, pat: str, kind: str, what: str, mark: str = "") -> bool:
    """Ручная джоба CI, которая сама чинит и коммитит (CI Robot): conan-lock-update, code-style-apply. Раз на head
    MR — нажать; уже нажимал — SkipItem (ждём её коммит). → False — такой кнопки в пайплайне нет."""
    tag, mark = f"{mr['id']}@{mr.get('sha', '')[:12]}", mark or f"fp_{kind}"
    if ctx.ledger.done(mark, tag):
        raise SkipItem(f"{mr['id']}: {', '.join(failed)} упал, {kind} на этом head уже нажимал — жду")
    job = next((j for j in gl.manual_jobs(mr["id"]) if fnmatch.fnmatch(j["name"], pat)), None)
    if not job:
        return False
    ctx.effect(
        f"play manual job «{job['name']}»",
        mr["id"],
        lambda: gl.play_job(mr["id"], job["id"]),
        audit=f"fix_pipeline.{kind.replace('-', '_')}",
        detail=job["name"],
        mark=(mark, tag),
    )
    journal(ctx, mr, kind, f"{mr['id']}: {', '.join(failed)} → {job['name']}")
    ctx.report(mr, f"{', '.join(failed)} упал — нажал «{job['name']}» ({what})")
    return True
