"""Безжалостный фильтр отчёта модели: critical + ≤ max_nits nit, привязка к строкам диффа, без дублей написанного."""

from __future__ import annotations

import re

from orchestrator.core.errors import SkipItem
from orchestrator.services.engines.opencode import _extract_json
from orchestrator.agents import prompts
from orchestrator.agents.care.mr.review import context, diff
from orchestrator.agents.care.mr.review.models import CRITICAL, NIT, Finding
from orchestrator.agents.care.mr.review.queue import wake_again


def _norm(t: str) -> str:
    return " ".join(re.sub(r"[«»\"'`*_]", "", t or "").lower().split())


def filter_findings(ctx, eng, report: str, mr, diff_anchors, *, follow_up=False, task: str = "") -> list[Finding]:
    """Отчёт модели → замечания к публикации. Сопровождение — без nit. «По задаче не сделано» — только с дословной
    цитатой требования. Фильтр не ответил JSON — MR в wake, SkipItem."""
    st = ctx.settings
    max_comments = int(st.get("review.max_comments_per_mr", 6))
    max_nits = 0 if follow_up else int(st.get("review.max_nits_per_mr", 3))
    prompt = prompts.render(
        "review.filter",
        mode=prompts.text("review.filter_followup_mode") if follow_up else "",
        max_nits=max_nits,
        style=prompts.text("review.style"),
        anchors=diff.render_anchors(diff_anchors),
        context=context.description(mr) + task,
        existing=context.existing(mr),
        report=report[:60000],
        max_comments=max_comments,
    )
    data = _extract_json(eng.ask(prompt))
    if not (isinstance(data, list) or (isinstance(data, dict) and "findings" in data)):
        wake_again(ctx, mr)
        raise SkipItem(f"{mr['id']}: фильтр ревью не ответил JSON — повторю в следующий раз")
    raw = data.get("findings") if isinstance(data, dict) else data
    out = []
    for f in raw if isinstance(raw, list) else []:
        if not isinstance(f, dict) or not str(f.get("comment") or "").strip():
            continue
        line = f.get("line") if isinstance(f.get("line"), int) else 0
        path = str(f.get("file") or "")
        if line and line not in diff_anchors.get(path, []):
            line = 0  # строка не из диффа — общим комментом с файлом
        sev = f.get("severity")
        if sev == "task":
            # «по задаче не сделано» — только с дословной цитатой требования (защита от придумок, как в task_review)
            quote = _norm(str(f.get("quote") or ""))
            if len(quote) < 12 or quote not in _norm(task):
                continue
        out.append(Finding(CRITICAL if sev in ("critical", "task") else NIT, path, line, str(f["comment"]).strip()))
    crit = [f for f in out if f.severity == CRITICAL]
    nits = [f for f in out if f.severity != CRITICAL][:max_nits]
    return (crit + nits)[:max_comments]
