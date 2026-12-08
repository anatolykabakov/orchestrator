"""Свежий пакет из моего MR / стабильный тег влитого — пин, lock, push (bump_deps)."""

from __future__ import annotations

from orchestrator.services.vcs.repo import repo_lock
from orchestrator.agents.care.mr import bump_deps as BD
from orchestrator.agents.taskctx import lockdir
from orchestrator.agents.care.mr.pipeline.models import Outcome
from orchestrator.agents.care.mr.pipeline.report import journal


def need_bump(ctx, gl, mr):
    """Пины, которые пора двигать (bump_deps.plan) → план или пусто."""
    return BD.plan(ctx, mr)


def do_bump(ctx, gl, mr, bumps):
    """Свежий пакет из моего MR / стабильный тег влитого — пин, lock скриптом, push (bump_deps).
    До разбора CI: красный CI часто лечится новой версией зависимости, не кодером."""
    with repo_lock(lockdir(ctx), mr["project"]):
        note = BD.apply(ctx, mr, bumps)
    journal(ctx, mr, "bump", f"{mr['id']}: {note}")
    return Outcome(mr["id"], "bump", pushed=not ctx.dry_run)
