"""Отчёт: строка по MR в уведомление (ссылки на замечания и ответы), запись в журнал, итог прогона."""

from __future__ import annotations

import collections
import json

from orchestrator.agents.care.mr.review.models import Outcome


def report_mr(ctx, mr, out: Outcome) -> None:
    parts = []
    if out.posted:
        parts.append(ctx.links(mr, out.links["posted"], "замечаний"))
    if out.closed:
        parts.append(ctx.links(mr, out.links["closed"], "закрыл тредов"))
    if out.replied:
        parts.append(ctx.links(mr, out.links["replied"], "ответил"))
    if out.approval == "approved":
        parts.append("апрув")
    if not parts and out.mode == "review" and not ctx.dry_run:
        parts.append("замечаний нет")
    if parts:
        ctx.report(mr, "ревью: " + "; ".join(parts))
    detail = {k: v for k, v in out.result().items() if k != "findings"}
    ctx.ledger.audit("review.run", mr["id"], "ok", json.dumps(detail, ensure_ascii=False)[:200], run_id=ctx.run_id)


def report(ctx, results):
    results = [r for r in results if r]
    total = sum(len(r["findings"]) for r in results)
    posted = sum(r["posted"] for r in results)
    statuses = collections.Counter(r.get("status", "?") for r in results)
    ctx.log.info(
        f"ревью готово: MR={len(results)} findings={total} posted={posted}"
        + (" | " + " ".join(f"{k}={v}" for k, v in statuses.items()) if statuses else "")
    )
    return {"reviewed": len(results), "findings": total, "posted": posted, "details": results}
