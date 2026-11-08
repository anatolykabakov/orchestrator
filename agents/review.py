"""mr_review — ревью чужих MR через opencode (read-only), findings → комменты.

Пайплайн: очередь чужих MR → cap → ревью каждого → отчёт. review_one: opencode в чекауте
ветки MR сам читает/грепает код и зовёт MCP-тулзы (ci_health/mr_diff/gitlab_file/grep для
кросс-репо в правильной версии) → findings → verify (отсев ложных) → комменты под acting-гейтом.
Один плохой MR не рушит остальные (ForEach on_error="collect").
"""

from __future__ import annotations

import os
import re

from ..core import ForEach, Filter, Limit, Produce, registry
from ..core.errors import SkipItem
from ..services import ensure_repo, join_runbooks
from . import prompts

# flash рассуждает вслух и сам же отклоняет «дефект» — режем такие note до verify
_REJECT = (
    "не подтвержд",
    "не является дефект",
    "это не дефект",
    "ложное срабат",
    "лишняя работа",
    "дефекта нет",
    "не дефект",
)


def _field(block: str, name: str, default: str = "") -> str:
    m = re.search(rf"^{name}:\s*(.+)$", block, re.MULTILINE)
    return m.group(1).strip() if m else default


def _parse_findings(text: str) -> list[dict]:
    """Блоки `=== finding ===` (file/line/severity/note) из ответа opencode."""
    out = []
    for block in re.split(r"^===\s*finding\s*===\s*$", text or "", flags=re.MULTILINE):
        block = block.strip()
        if "note:" not in block:
            continue
        note = _field(block, "note")
        if not note or any(m in note.lower() for m in _REJECT):
            continue
        line = _field(block, "line", "0")
        out.append(
            {
                "file": _field(block, "file"),
                "severity": _field(block, "severity", "info"),
                "line": int(line) if line.isdigit() else 0,
                "note": note,
            }
        )
    return out


@registry.agent("review.select_queue")
def select_queue(ctx, _params):
    gl = ctx.services.gitlab
    projects = ctx.settings.get("review.projects", [])
    queue = getattr(gl, "review_queue", gl.open_mrs)  # прод: MR где я ревьюер; fake: все
    mrs = queue(projects or None)
    ctx.log.info(f"очередь ревью: {len(mrs)} MR")
    return mrs


def _cap(ctx):
    return ctx.settings.get("review.max_mrs_per_run", 3)


def _verify_ok(ctx, finding: dict, diff: str) -> bool:
    """Отсев ложного срабатывания: opencode.ask по VERIFY → verdict: ok|no."""
    ans = ctx.services.opencode.ask(
        prompts.VERIFY.format(finding=finding.get("note", ""), diff=diff)
    )
    m = re.search(r"verdict:\s*(ok|no)", ans or "", re.IGNORECASE)
    return bool(m) and m.group(1).lower() == "ok"


@registry.agent("review.one_mr")
def review_one(ctx, mr):
    # dedup: не ревьюим один и тот же head повторно (авто-расписание не спамит).
    sha = mr.get("sha", "")
    if sha and ctx.ledger.done("reviewed", f"{mr['id']}@{sha}"):
        raise SkipItem(f"{mr['id']}: уже ревьюил @{sha[:8]}")
    gl = ctx.services.gitlab
    diff = gl.diff(mr["id"])
    wt = ensure_repo(ctx.settings, gl, mr["project"], mr.get("branch", ""), ctx.log)
    if not wt:
        raise SkipItem(f"{mr['id']}: не удалось получить рабочее дерево для ревью")
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    # своя сессия ревьюера по MR: ревьюер ≠ автор, в сессию задачи не пишет; повторное ревью
    # того же MR помнит прошлое.
    skey = f"opencode.review.{mr['id']}"
    resume = ctx.ledger.get_state(skey, "") or ""

    rbk = join_runbooks(
        ctx.services.usecase_runbooks.get("mr_review"), ctx.services.runbooks.get(mr["project"])
    )
    prompt = (
        prompts.REVIEW_SYS
        + "\n\n"
        + (f"# РУНБУК (ориентир; при расхождении верь коду)\n{rbk}\n\n" if rbk else "")
        + prompts.REVIEW.format(diff=diff)
        + "\n\nТы в рабочем дереве ветки MR (read-only). Изучай код (read/grep/bash) и "
        "MCP-тулзы (ci_health/mr_diff/gitlab_file/gitlab_grep) — НЕ правь файлы. Выдай "
        "только подтверждённые дефекты блоками `=== finding ===`."
    )
    final, sid = ctx.services.opencode.run(
        prompt,
        cwd=wt,
        resume=resume,
        stream_path=os.path.join(tracedir, f"oc-review-{ctx.run_id}.jsonl"),
    )
    if sid:  # сессия ревью opencode: reuse + ручное подключение
        ctx.ledger.set_state(skey, sid)
        ctx.services.opencode.dump_session(
            sid, wt, os.path.join(tracedir, f"oc-review-{ctx.run_id}.md")
        )

    kept = [f for f in _parse_findings(final) if _verify_ok(ctx, f, diff)]
    posted = 0
    for f in kept:
        if ctx.acting("post review comment", f"{mr['id']} L{f['line']}"):
            gl.post_comment(mr["id"], f["line"], f["note"])
            posted += 1
        ctx.ledger.audit(
            "review.comment",
            mr["id"],
            "ok" if not ctx.dry_run else "dry",
            f["note"][:60],
            run_id=ctx.run_id,
        )
    if sha and not ctx.dry_run:  # отметить head отревьюенным (и при 0 findings)
        ctx.ledger.mark("reviewed", f"{mr['id']}@{sha}")
    ctx.ledger.audit(
        "review.run", mr["id"], "ok", f"findings={len(kept)} posted={posted}", run_id=ctx.run_id
    )
    return {"mr": mr["id"], "findings": kept, "posted": posted}


@registry.agent("review.report")
def report(ctx, results):
    results = [r for r in results if r]
    total = sum(len(r["findings"]) for r in results)
    posted = sum(r["posted"] for r in results)
    ctx.log.info(f"ревью готово: MR={len(results)} findings={total} posted={posted}")
    return {"reviewed": len(results), "findings": total, "posted": posted, "details": results}


mr_review = registry.pipeline(
    "mr_review",
    [
        Produce(lambda ctx: None),  # источник: игнорируем job-params
        select_queue,
        Filter(lambda m: not m.get("mine")),  # чужие MR
        Limit(_cap),  # cap из settings
        ForEach(review_one, on_error="collect"),
        report,
    ],
)
