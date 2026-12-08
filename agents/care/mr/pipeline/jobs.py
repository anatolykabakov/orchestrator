"""Джобы CI без кода: нажать ручные (play_manual), перезапустить упавшие по стенду (retry_jobs)."""

from __future__ import annotations

import fnmatch

from orchestrator.agents.care.mr.pipeline.models import Outcome
from orchestrator.agents.care.mr.pipeline.report import journal, to_human


def _to_play(ctx, mr) -> list[dict]:
    """Ручные джобы MR, которые нажимаем сами (`fix_pipeline.play_manual`: проект/glob → имена
    джоб; `*` — все проекты): adcu_soc_sw — сборка, пакеты — cpp_publish (экспериментальный
    conan-пакет `@atom/mr-<iid>`). Только ставшие активными (status=manual) и один раз на head."""
    rules = ctx.settings.get("fix_pipeline.play_manual", {}) or {}
    names = {n for pat, ns in rules.items() if fnmatch.fnmatch(mr["project"], pat) for n in ns or []}
    gl = ctx.services.gitlab
    if not names:
        return []
    sha = mr.get("sha", "")[:12]
    return [
        j
        for j in gl.manual_jobs(mr["id"])
        if j["name"] in names and not ctx.ledger.done("fp_play", f"{mr['id']}@{sha}:{j['name']}")
    ]


def _play_manual(ctx, mr, jobs) -> list[str]:
    gl, sha = ctx.services.gitlab, mr.get("sha", "")[:12]
    played = []
    for j in jobs:
        ctx.effect(
            f"play manual job «{j['name']}»",
            mr["id"],
            lambda j=j: gl.play_job(mr["id"], j["id"]),
            audit="fix_pipeline.play",
            detail=j["name"],
            mark=("fp_play", f"{mr['id']}@{sha}:{j['name']}"),
        )
        if ctx.dry_run:
            ctx.ledger.audit("fix_pipeline.play", mr["id"], "dry", j["name"], run_id=ctx.run_id)
        played.append(j["name"])
    return played


def need_play(ctx, gl, mr):
    if gl.ci(mr["id"])["status"] == "failed":
        return []
    jobs = _to_play(ctx, mr)
    if jobs and not ctx.dry_run:
        from orchestrator.agents.taskctx import work_pending

        busy = work_pending(ctx, mr)
        if busy:  # head вот-вот сменится — сборка TDA4 (~20 мин) впустую; нажмём на новом head
            ctx.log.info(f"fix_pipeline {mr['id']}: play отложен — {busy}")
            return []
    return jobs


def do_play(ctx, gl, mr, jobs):
    """CI не красный, активна ручная джоба из play_manual (сборка adcu, cpp_publish) — нажать."""
    names = _play_manual(ctx, mr, jobs)
    journal(ctx, mr, "play", f"{mr['id']}: {', '.join(names)}")
    # рутина на каждый новый head (сборка adcu, cpp_publish) — в лог, не в канал: в канал — только то, что
    # требует внимания (красный CI, «к тебе»)
    ctx.log.info(f"fix_pipeline {mr['id']}: нажал " + ", ".join(f"«{n}»" for n in names))
    return Outcome(mr["id"], "play")


def need_retry(ctx, gl, mr):
    """Упавшая джоба из `fix_pipeline.retry_jobs` (проект/glob → шаблоны имён по порядку): HIL-прогоны
    на стенде (adcu `auto_tests::neo-*`) падают по состоянию стенда, а не кода — их достаточно
    перезапустить. Порядок шаблонов — порядок перезапуска: пока раньшая джоба списка идёт или ждёт,
    позднюю (гейт по её результату, `test-status::*`) не трогаем. Не больше `max_job_retries` на
    (head, имя джобы)."""
    rules = ctx.settings.get("fix_pipeline.retry_jobs", {}) or {}
    pats = [p for proj, ps in rules.items() if fnmatch.fnmatch(mr["project"], proj) for p in ps or []]
    if not pats:
        return None
    jobs = gl.jobs(mr["id"])
    limit = int(ctx.settings.get("fix_pipeline.max_job_retries", 2))
    sha = mr.get("sha", "")[:12]
    for pat in pats:
        mine = [j for j in jobs if fnmatch.fnmatch(j["name"], pat)]
        if any(j["status"] in ("running", "pending", "created", "waiting_for_resource") for j in mine):
            return None  # перезапущенная раньше джоба ещё идёт — ждём её, гейты после
        for j in mine:
            if j["status"] != "failed":
                continue
            tries = int(ctx.ledger.get_state(f"fp_retry.{mr['id']}@{sha}:{j['name']}", "0") or 0)
            if tries < limit:
                return j
    return None


def do_retry(ctx, gl, mr, job):
    from orchestrator.core import autonomy

    if not autonomy.does(ctx, "retry_ci", owner=False):
        to_human(ctx, mr, f"упала «{job['name']}» — перезапуск по рамкам автономии решаешь ты")
        return Outcome(mr["id"], "ask_retry")
    sha = mr.get("sha", "")[:12]
    key = f"fp_retry.{mr['id']}@{sha}:{job['name']}"
    tries = int(ctx.ledger.get_state(key, "0") or 0) + 1
    if ctx.effect(
        f"retry job «{job['name']}» ({tries})",
        mr["id"],
        lambda: gl.retry_job(mr["id"], job["id"]) or True,
        audit="fix_pipeline.retry_job",
        detail=job["name"],
    ):
        ctx.ledger.set_state(key, str(tries))
    if ctx.dry_run:
        ctx.ledger.audit("fix_pipeline.retry_job", mr["id"], "dry", job["name"], run_id=ctx.run_id)
    ctx.report(mr, f"перезапустил «{job['name']}» (попытка {tries})")
    return Outcome(mr["id"], "retry_job")
