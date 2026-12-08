"""Публикация замечаний комментариями на строки диффа: в пределах бюджета комментариев на MR, без дублей строк."""

from __future__ import annotations

from orchestrator.agents.care.mr.review.models import Finding


def post_findings(ctx, gl, mr, findings: list[Finding], st, ids: list) -> int:
    """→ сколько опубликовано; id нот — в ids (ссылки в уведомлении)."""
    budget = int(ctx.settings.get("review.max_comments_per_mr", 6)) - int(st.get("comments", 0))
    seen = {(t.get("path"), t.get("line")) for t in mr.get("my_threads", [])}
    posted = 0
    for f in findings:
        if posted >= budget or (f.file, f.line) in seen and f.line:
            continue
        if ctx.dry_run:  # dry — намерение в журнал (ревью «вхолостую» смотрят по audit)
            ctx.ledger.audit("review.comment", mr["id"], "dry", f.comment[:60], run_id=ctx.run_id)
        nid = ctx.effect(
            "post review comment",
            f"{mr['id']} {f.file}:{f.line}",
            lambda f=f: gl.post_comment(mr["id"], f.line, f.comment, path=f.file) or "",
            audit="review.comment",
            audit_target=mr["id"],
            detail=f.comment[:60],
        )
        if nid is not None:
            posted += 1
            ids.append(nid)
    return posted
