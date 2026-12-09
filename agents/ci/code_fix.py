"""Код-поломка CI → ход кодера в сессии задачи: трейс → правка → work.land; откат самого MR — не пушим."""

from __future__ import annotations

from orchestrator.core.errors import Later, SkipItem
from orchestrator.core.services.vcs.repo import discard
from orchestrator.core.services.vcs.repo import git as run_git
from orchestrator.core.services.gitlab_api.live import trace_errors
from orchestrator.agents.shared import prompts, land
from orchestrator.agents.shared.session import (
    coder_turn,
    lockdir,
    open_task_session,
    parent_ticket,
    repo_dir,
    resumed,
    session_key,
)
from orchestrator.agents.ci.models import Outcome
from orchestrator.agents.ci.report import first_line, journal, to_human


def fix_msg(diagnosis: str) -> str:
    """Сообщение коммита из строки cause: диагноза (без AI-атрибуции): заголовок до 72 знаков по границе слова, причина
    целиком — в теле (27.11 lmb!195: «fix: включение … при незакр» — обрезано посреди слова, причины не видно)."""
    for ln in (diagnosis or "").splitlines():
        if ln.strip().lower().startswith("cause:"):
            cause = ln.split(":", 1)[1].strip()
            head = cause if len(cause) <= 67 else cause[:67].rsplit(" ", 1)[0].rstrip(",;:—-") + "…"
            return f"fix: {head}" + (f"\n\n{cause}" if head != cause else "")
    return "fix: resolve red CI"


def reverted_own(mr_diff: str, fix_diff: str) -> list[str]:
    """Строки, которые правка CI удаляет, хотя их добавил сам MR, — починка откатом того, о чём MR (27.11 lmb!195:
    fix-pipeline выключил cap_span_to_observation, ради которого MR и был, и написал об этом только в CHANGELOG)."""

    def body(diff: str, sign: str) -> set[str]:
        return {
            ln[1:].strip()
            for ln in (diff or "").splitlines()
            if ln.startswith(sign) and not ln.startswith(sign * 3) and len(ln[1:].strip()) >= 4
        }

    return sorted(body(mr_diff, "+") & body(fix_diff, "-"))


def code_fix(ctx, mr) -> Outcome:
    """Починка CI ходом кодера в сессии задачи — под локом сессии (архитектура c).

    * трейс упавшей джобы — отфильтрованными строками ошибок, с именем и стадией джобы;
    * правка откатывает строки, которые добавил сам MR, — не пушим, решать человеку (27.11 lmb!195);
    * посадка — work.land (пины, lock, стиль, сборка, ход починки, push с lease); нет правок или красная — человеку.
    """
    from orchestrator.core.slots import session_chain

    with session_chain(session_key(mr), lockdir(ctx)):
        return _code_fix_locked(ctx, mr)


def _code_fix_locked(ctx, mr) -> Outcome:
    gl, git, eng = ctx.services.gitlab, ctx.services.git, ctx.services.engine
    wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
    if not wt:
        raise SkipItem(f"{mr['id']}: не удалось подготовить чекаут для фикса")
    job, trace = _failed_trace(gl, mr)
    diagnosis, sid = _coder_turn(ctx, mr, wt, trace, eng)
    _refuse_revert(ctx, mr, wt, job, diagnosis)
    pushed = _land(ctx, mr, wt, diagnosis, sid, eng)
    files = run_git(wt.path, "diff", "--name-only", "HEAD~1", "HEAD").stdout.split() if pushed else []
    ctx.ledger.audit("fix_pipeline.code_fix", mr["id"], "ok" if pushed else "dry", diagnosis[:60], run_id=ctx.run_id)
    journal(ctx, mr, "code-fix", diagnosis[:200])
    ctx.report(mr, f"починил CI ({len(files)} файл(ов)), push: {first_line(diagnosis)}")
    return Outcome(mr["id"], "code-fix", pushed=pushed, files=files)


def _failed_trace(gl, mr) -> tuple[dict | None, str]:
    """Упавшая джоба и её трейс → (джоба, строки ошибок с именем и стадией джобы)."""
    job, raw = gl.failed_trace(mr["id"])  # имя и стадия упавшей джобы — модель не угадывает, что упало (аудит 21.11)
    # цельный трейс не влазит в окно — отфильтрованные строки ошибок.
    trace = trace_errors(raw) if raw else "(трейс пуст)"
    if job:
        trace = f"упала джоба {job.get('name', '?')} (стадия {job.get('stage', '?')})\n{trace}"
    return job, trace


def _coder_turn(ctx, mr, wt, trace, eng) -> tuple[str, str]:
    """Ход кодера в сессии задачи: причина по трейсу и правка → (диагноз, сессия). Чужой MR (--mr) — своя сессия."""
    key = session_key(mr)  # свой MR → сессия задачи; чужой (--mr) → своя по MR
    sid, prefix = open_task_session(ctx, key, parent_ticket(mr), mr, "pipeline-ctx", eng=eng)
    runbook, sent = prompts.runbooks_once(
        ctx, sid, [ctx.services.usecase_runbooks.item("fix_pipeline"), ctx.services.runbooks.item(mr["project"])]
    )
    rules, sent2 = prompts.rules(ctx, sid, "fix_pipeline.fix_ci_rules", "Правила починки CI")
    coder_msg = prompts.render(
        "fix_pipeline.fix_ci",
        tools=prompts.tools_note(resumed(eng, sid)),
        context=prefix,
        rules=rules,
        runbook=runbook,
        mr=mr["id"],
        sha=mr.get("sha", "")[:8],
        trace=trace,
        repo_dir=repo_dir(ctx, wt.path),
    )
    final, sid = coder_turn(ctx, coder_msg, key=key, sid=sid, repo_path=wt.path, tag="pipeline", eng=eng)
    prompts.mark_sent(ctx, sid, sent + sent2)
    if sid:
        ctx.ledger.audit("fix_pipeline.opencode", mr["id"], "ok", sid, run_id=ctx.run_id)
    return (final or "").strip(), sid


def _refuse_revert(ctx, mr, wt, job, diagnosis) -> None:
    """Правка удаляет строки, которые добавил сам MR, — починка откатом того, о чём MR: откат, к человеку."""
    try:
        undone = reverted_own(ctx.services.gitlab.diff(mr["id"]), run_git(wt.path, "diff", "HEAD").stdout)
    except Exception:  # noqa: BLE001 — проверка вспомогательная
        undone = []
    if undone:  # чинит CI, откатывая сам MR, — решать человеку, не пушим
        failed = (job or {}).get("name") or "CI"
        discard(wt.path, wt.remote_sha)
        to_human(
            ctx,
            mr,
            f"{failed} красный; кодер чинит откатом части самого MR ({'; '.join(x[:60] for x in undone[:3])}) — не пушу, "
            f"решать тебе. Диагноз: {first_line(diagnosis)}",
        )


def _land(ctx, mr, wt, diagnosis, sid, eng) -> bool:
    """Посадка — общая с правками по тредам и задачам (land.land): пины задачи, lock, стиль, сборка, ход починки,
    push → запушено (dry — False). Пины ждут сборку — SkipItem; нет правок или красная — к человеку."""
    repair = land.repairer(ctx, eng, {"sid": sid}, repo_dir(ctx, wt.path), "pipeline-repair", mr["project"], wt.path)
    try:
        landed, _sha = land.land(ctx, mr, wt, True, fix_msg(diagnosis), repair=repair)
    except Later as e:
        raise SkipItem(f"{mr['id']}: {e}") from e
    if landed is None:
        ctx.log.warn(f"{mr['id']}: кодер не дал правок — {diagnosis[:160]}")
        to_human(ctx, mr, "CI красный, кодер не дал правок")
    if not landed and not ctx.dry_run:
        to_human(ctx, mr, "CI красный, правка кодера не прошла сборку — не пушу")
    return bool(landed)
