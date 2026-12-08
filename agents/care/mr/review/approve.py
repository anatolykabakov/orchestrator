"""Апрув от моего имени: условие конъюнктивное и по полям GitLab, а не по мнению модели."""

from __future__ import annotations

from orchestrator.agents.care.mr.review.models import CLEAN, THREADS_CLOSED


def blockers(ctx, gl, mr, *, findings: int, delta_kind: str) -> list[str]:
    """Что мешает апруву → список причин ([] — можно)."""
    if not ctx.settings.get("review.approve", True):
        return ["апрув выключен (review.approve)"]
    out = []
    if findings:
        out.append(f"в этом проходе {findings} замечаний")
    if delta_kind == "unknown":
        out.append("rebase, что поменялось — неизвестно")
    if mr.get("draft"):
        out.append("черновик")
    if mr.get("has_conflicts"):
        out.append("конфликты с target")
    if not mr.get("blocking_resolved", True):
        out.append("есть нерешённые обсуждения")
    open_mine = [t for t in mr.get("my_threads", []) if not t.get("resolved")]
    if open_mine:
        out.append(f"моих открытых тредов: {len(open_mine)}")
    pl = mr.get("pipeline") or {}
    if pl.get("status") != "success":
        out.append(f"пайплайн {pl.get('status') or 'нет'}")
    elif pl.get("sha") and mr.get("sha") and pl["sha"] != mr["sha"]:
        out.append("пайплайн зелёный не на текущем head")
    a = gl.approvals(mr["id"])
    if not a:
        out.append("не прочитал состояние апрувов")
    elif a.get("user_has_approved"):
        out.append("уже апрувил")
    elif a.get("user_can_approve") is False:
        out.append("GitLab не даёт мне апрувить")
    return out


def approve(ctx, gl, mr, *, findings: int, delta_kind: str, first: bool) -> str:
    """Апрув со свежими полями MR и общим комментарием → approved | dry | ''. Свой MR не апрувим; head сдвинулся
    после ревью — не апрувим."""
    if mr.get("mine"):
        return ""  # свой MR не апрувим — ревью ассистента для автора, замечания разбирает ассистент правок
    fresh = gl.get_mr(mr["id"]) or mr  # пайплайн и треды двигаются, пока идёт ревью
    reviewed = mr.get("sha", "")  # head, который смотрело ревью (ход — десятки минут)
    stop = blockers(ctx, gl, fresh, findings=findings, delta_kind=delta_kind)
    if reviewed and fresh.get("sha") and fresh["sha"] != reviewed:
        # аудит ponytail 15.11: автор запушил во время ревью, CI успел позеленеть — апрув ушёл бы на непросмотренный код
        stop.append(f"head сдвинулся после ревью ({reviewed[:8]} → {fresh['sha'][:8]})")
    if stop:
        ctx.log.info(f"{mr['id']}: не апрувлю — {'; '.join(stop)}")
        return ""
    if ctx.dry_run:
        ctx.acting("approve", mr["id"])
        return "dry"

    def _approve():
        if not gl.approve(mr["id"], reviewed or fresh.get("sha", "")):  # GitLab отклонит, если head уже другой
            return False
        gl.post_note(mr["id"], CLEAN if first else THREADS_CLOSED, role="review")
        return True

    if not ctx.effect(
        "approve", mr["id"], _approve, audit="review.approve", detail=lambda ok: "" if ok else "GitLab не принял апрув"
    ):
        ctx.log.warn(f"{mr['id']}: GitLab не принял апрув")
        return ""
    return "approved"
