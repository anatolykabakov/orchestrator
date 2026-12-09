"""Журнал и отчёт: действие в журнал, «❗ к тебе» (SkipItem), итог прогона."""

from __future__ import annotations

import collections

from orchestrator.core.errors import SkipItem


def journal(ctx, mr, kind, text):
    """Действие пайплайна в журнал (память по задаче теперь в сессиях opencode)."""
    ctx.ledger.audit(f"fix_pipeline.{kind}", mr["id"], "note", text[:200], run_id=ctx.run_id)


def first_line(text: str, n: int = 140) -> str:
    ln = next((x.strip() for x in (text or "").splitlines() if x.strip()), "")
    return ln[:n] + ("…" if len(ln) > n else "")


def to_human(ctx, mr, why: str):
    """Не смогли — к человеку: ❗ в уведомление (раз на head MR) и SkipItem."""
    ctx.report(mr, f"❗ к тебе: {why}", once=f"fp:{mr['id']}@{mr.get('sha', '')[:12]}:{why[:40]}")
    raise SkipItem(f"{mr['id']}: {why}; к человеку")


def report(ctx, results):
    results = [r for r in results if r]
    acts = [a for r in results for a in r["actions"]]
    diag = sum(r["diagnose_steps"] for r in results)
    statuses = collections.Counter(r.get("status", "?") for r in results)
    ctx.log.info(
        f"fix-pipeline готово: MR={len(results)} actions={acts} diagnose_tool_calls={diag} | "
        + " ".join(f"{k}={v}" for k, v in statuses.items())
    )
    return {"mrs": len(results), "actions": acts, "diagnose_steps": diag, "details": results}
