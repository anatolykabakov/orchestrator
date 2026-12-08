"""Что брать: мои MR, которым нужен хоть один шаг доводки (wake / полный обход раз в час), не на паузе."""

from __future__ import annotations

from orchestrator.agents.care.mr.pipeline.one import STEPS


def _held(ctx, mr) -> bool:
    """MR на паузе (inbox/hold: «пока ничего не правьте») — CI не чиним и не ребейзим."""
    from orchestrator.agents.inbox import hold

    h = hold.active(ctx, mr)
    if h:
        ctx.log.info(f"{mr['id']}: на паузе по просьбе {h.get('who', '?')} — не трогаю")
    return bool(h)


def select_mrs(ctx, _params):
    gl = ctx.services.gitlab
    projects = ctx.settings.get("review.projects", [])
    targeted = bool(gl.targets)  # явный --mr: чиним и чужой MR (не требуем авторства)
    if targeted:
        mrs = gl.open_mrs(projects or None)
    else:
        # полный обход раз в час (target ушёл вперёд — событием не видно); между ними — MR с событием CI / мержа
        from orchestrator.agents.care.events import wake
        from orchestrator.agents.inbox.gitlab.queue import by_id

        g = wake.gate(ctx, "fix-pipeline")
        if g is None:
            return []
        full, keys = g
        mrs = gl.open_mrs(projects or None) if full else by_id(ctx, gl, keys)
    cands = [
        m
        for m in mrs
        if (targeted or m.get("mine")) and not _held(ctx, m) and any(need(ctx, gl, m) for _, need, _ in STEPS)
    ]
    ctx.log.info(f"MR к доводке: {len(cands)}")
    return cands
