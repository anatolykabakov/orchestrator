"""Отчёт по MR («❗ к тебе» и строки) и итог прогона."""

from __future__ import annotations

import collections


from orchestrator.agents.inbox.gitlab.models import ANSWER, ELSEWHERE, FIX, Outcome


def report_mr(ctx, mr, links: dict, r: Outcome) -> None:
    """Строка «что сделал» по MR для уведомления: ссылки на ответы и разделения."""
    parts = [
        ctx.links(mr, links[verdict], label, after)
        for verdict, label, after in (
            (FIX, "поправил", f" в {r.sha[:8]}"),
            (ANSWER, "ответил", ""),
            (ELSEWHERE, "взял правки в другие MR", ""),
        )
        if links[verdict]
    ]
    parts += [f"разделил по ревью → {s['mr']} ({s['mode']})" for s in r.splits.values() if s.get("ok") and s.get("mr")]
    if parts:
        ctx.report(mr, "; ".join(parts))


def report(ctx, results):
    results = [r for r in results if r]
    s = {k: sum(r.get(k, 0) for r in results) for k in ("fixed", "answered", "human", "skipped", "replied")}
    ctx.log.info(
        f"gitlab-comments готово: MR={len(results)} правка={s['fixed']} ответ={s['answered']} "
        f"человеку={s['human']} пропуск={s['skipped']} | "
        + " ".join(f"{k}={v}" for k, v in collections.Counter(r.get("status", "?") for r in results).items())
    )
    return {"mrs": len(results), **s, "details": results}
