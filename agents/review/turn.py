"""Ходы модели в чекауте MR (reader): исчерпывающее первое ревью и сопровождение (мои треды + новые коммиты)."""

from __future__ import annotations

import os

from orchestrator.core.services.engines.opencode import _extract_json
from orchestrator.agents.shared import prompts
from orchestrator.agents.shared.session import READER
from orchestrator.agents.review import context, diff


def run_model(ctx, eng, prompt, wt, tag) -> tuple[str, str]:
    """Ход модели в чекауте MR → (ответ, сессия). Пустой ответ (обрыв соединения с qwen — ECONNRESET, таймаут) —
    одна повторная попытка; снова пусто — '' (ревью не засчитывается, см. one.review_one)."""
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    sid = ""
    for attempt in (1, 2):
        final, _sid = eng.run(
            prompt,
            cwd=wt,
            agent=READER,
            stream_path=os.path.join(tracedir, f"oc-review-{tag}-{ctx.run_id}-{attempt}.jsonl"),
        )
        sid = _sid or sid
        if (final or "").strip():
            return final, sid
        ctx.log.warn(f"ревью {tag}: пустой ответ модели (попытка {attempt})")
    return "", sid


def review_pass(ctx, eng, mr, wt, target, runbook, task) -> tuple[str, str]:
    """Первое ревью: исчерпывающий отчёт модели (Claude — `/code-review high`, opencode — тот же наказ текстом)
    → (отчёт, сессия)."""
    base = diff.merge_base(wt, target)
    slash = f"/code-review {ctx.settings.get('review.effort', 'high')}\n\n" if eng.name == "claude" else ""
    prompt = prompts.render(
        "review.review",
        clone=wt,
        head=diff.head(wt),
        slash=slash,
        runbook=runbook,
        mr=mr["id"],
        title=mr.get("title", ""),
        target=target,
        base=base,
        context=context.description(mr) + diff.stat(wt, base) + task,
    )
    return run_model(ctx, eng, prompt, wt, "full")


def followup_pass(ctx, eng, mr, wt, runbook, delta, open_mine, me) -> tuple[dict | None, str]:
    """Сопровождение: судьба каждого моего открытого треда и критичное в новых коммитах → (разобранный JSON | None,
    сессия)."""
    prompt = prompts.render(
        "review.followup",
        clone=wt,
        head=diff.head(wt),
        runbook=runbook,
        mr=mr["id"],
        title=mr.get("title", ""),
        context=context.description(mr),
        delta=delta,
        existing=context.existing(mr, {t.get("id") for t in open_mine}),
        threads=context.render_threads(open_mine, me, mr),
        max_rounds=int(ctx.settings.get("review.max_rounds", 1)),
        style=prompts.text("review.style"),
    )
    final, sid = run_model(ctx, eng, prompt, wt, "followup")
    data = _extract_json(final)
    return (data if isinstance(data, dict) and ("threads" in data or "findings" in data) else None), sid


def new_findings(data: dict) -> str:
    """Замечания сопровождения по новым коммитам → текст отчёта для фильтра."""
    raw = data.get("findings") or []
    return "\n".join(
        f"- [{f.get('severity', 'critical')}] {f.get('file', '')}:{f.get('line', '')} " f"{f.get('comment', '')}"
        for f in raw
        if isinstance(f, dict)
    )
