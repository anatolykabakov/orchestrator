"""Один MR: первое ревью или сопровождение, затем апрув. Правила — в порядке проверки:

* мой MR на паузе («пока не правьте») — не ревьюим (queue.select_queue);
* head тот же и в моих тредах нет новых реплик — модель не зовём, только проверка апрува;
* ревью ходом модели — не больше review.max_mrs_per_run за прогон; до хода не дошло — место возвращается;
* чекаут общий с gitlab-comments / fix-pipeline — под repo_lock, и не посреди работы по MR (work_pending);
* дифф автора тот же (ребейз, бамп пина — fingerprint) — повторное ревью не нужно;
* пустой или неразборный ответ модели — не «замечаний нет»: не помечаем ревьюенным, не апрувим, MR снова в wake;
* критичное — проверка по коду в форке сессии (verify): опровергнутое не публикуется;
* публикуем не больше review.max_comments_per_mr на MR и не на строку, где мой тред уже есть;
* апрув блокирует найденное, а не только опубликованное; head сдвинулся после ревью — не апрувим;
* dry: ходы модели идут, комментарии и апрув — в журнал, состояние ревью в ledger не пишется.
"""

from __future__ import annotations

from orchestrator.core.errors import SkipItem
from orchestrator.services.vcs.repo import ensure_repo, repo_lock
from orchestrator.agents import prompts
from orchestrator.agents.taskctx import lockdir
from orchestrator.agents.care.mr.review import context, diff
from orchestrator.agents.care.mr.review.approve import approve
from orchestrator.agents.care.mr.review.findings import filter_findings
from orchestrator.agents.care.mr.review.models import CRITICAL, Outcome
from orchestrator.agents.care.mr.review.publish import post_findings
from orchestrator.agents.care.mr.review.queue import give_back_turn, remember, state, take_turn, wake_again
from orchestrator.agents.care.mr.review.report import report_mr
from orchestrator.agents.care.mr.review.threads import settle_threads
from orchestrator.agents.care.mr.review.turn import followup_pass, new_findings, review_pass
from orchestrator.agents.care.mr.review.verify import verify


class _NoTurn(SkipItem):
    """Пропуск ревью ДО хода модели — место в бюджете прогона возвращается."""


def review_one(ctx, mr) -> dict:
    gl = ctx.services.gitlab
    me = gl.me()
    st = state(ctx, mr)
    sha = mr.get("sha", "")
    open_mine = [t for t in mr.get("my_threads", []) if not t.get("resolved")]
    talked = any(t.get("notes") and not context.is_mine(t["notes"][-1], me, mr) for t in open_mine)
    if not st.get("head") and sha and ctx.ledger.done("reviewed", f"{mr['id']}@{sha}"):
        st = {"head": sha, "comments": len(mr.get("my_threads", []))}  # отревьюен прежней схемой
    first = not st.get("head")
    if not first and st["head"] == sha and not talked:
        # нового ничего: ни коммитов, ни ответов в моих тредах — модель не нужна, только апрув
        res = approve(ctx, gl, mr, findings=0, delta_kind="none", first=False)
        if res == "approved":
            ctx.report(mr, "ревью: апрув")
        raise SkipItem(f"{mr['id']}: без изменений @{sha[:8]}" + (" — апрув" if res == "approved" else ""))

    take_turn(ctx, mr)
    try:
        # чекаут демона общий с gitlab-comments/fix-pipeline (джобы параллельны): ensure_repo переключает
        # ветку и чистит дерево — не посреди чужой правки/сборки; ждём, пока репу отпустят
        with repo_lock(lockdir(ctx), mr["project"]):
            return _review_at(ctx, gl, mr, me=me, st=st, sha=sha, first=first, open_mine=open_mine, talked=talked)
    except _NoTurn:
        give_back_turn(ctx)
        raise


def _review_at(ctx, gl, mr, *, me, st, sha, first, open_mine, talked) -> dict:
    """Ревью в чекауте демона (под repo_lock) → итог прохода."""
    wt = _checkout(ctx, gl, mr)
    target = mr.get("target") or "master"
    fp = diff.fingerprint(wt, target)
    if not first and not talked and st.get("fp") == fp:
        remember(ctx, mr, head=sha, fp=fp)
        raise _NoTurn(f"{mr['id']}: @{sha[:8]} — дифф автора тот же (ребейз/бамп), ревью не нужно")

    eng = ctx.services.engine
    # рунбук юзкейса mr_review («только подтверждённое») — правила ФИЛЬТРА; проходу ревью («лучше лишнее») он
    # противоречил (аудит сессий 21.11) — сюда только рунбук репы
    runbook, _sent = prompts.runbooks_once(ctx, "", [ctx.services.runbooks.item(mr["project"])])
    anchors = diff.mr_anchors(gl, mr, wt, target)
    out = Outcome(mr["id"], "review" if first else "followup")
    if first:
        delta_kind, task = "none", context.task(ctx, gl, mr)
        report, sid = review_pass(ctx, eng, mr, wt, target, runbook, task)
        if not report.strip():
            # таймаут/сбой модели — это не «замечаний нет»: не помечаем ревьюенным и не апрувим
            wake_again(ctx, mr)
            raise SkipItem(f"{mr['id']}: ревью не получилось (пустой ответ модели) — повторю в следующий раз")
        out.findings = verify(ctx, eng, wt, sid, mr, filter_findings(ctx, eng, report, mr, anchors, task=task))
    else:
        delta_kind, delta = diff.delta(wt, st["head"], target)
        data, sid = followup_pass(ctx, eng, mr, wt, runbook, delta, open_mine, me)
        if data is None:
            wake_again(ctx, mr)
            raise SkipItem(f"{mr['id']}: сопровождение не получилось (ответ модели не разобран) — повторю")
        out.closed, out.replied, out.handed = settle_threads(ctx, gl, mr, data, open_mine, me, out.links)
        if delta_kind != "none" and data.get("findings"):  # критичное в новых коммитах — через тот же фильтр
            report = new_findings(data)
            out.findings = verify(ctx, eng, wt, sid, mr, filter_findings(ctx, eng, report, mr, anchors, follow_up=True))
    out.posted = post_findings(ctx, gl, mr, out.findings, st, out.links["posted"])
    remember(ctx, mr, head=sha, fp=fp, comments=int(st.get("comments", 0)) + out.posted)

    # блокирует апрув то, что НАЙДЕНО, а не только опубликовано: при исчерпанном лимите комментариев или
    # дубле строки posted=0, а critical есть — иначе апрув «замечаний нет» от имени владельца (ревью кода, H3)
    critical = sum(1 for f in out.findings if f.severity == CRITICAL)
    out.approval = approve(ctx, gl, mr, findings=max(out.posted, critical), delta_kind=delta_kind, first=first)
    out.status = _status(out, critical)
    report_mr(ctx, mr, out)
    return out.result()


def _checkout(ctx, gl, mr) -> str:
    """Чекаут ветки MR → путь. По MR идёт работа или дерева нет — _NoTurn (MR снова в wake)."""
    from orchestrator.agents.taskctx import work_pending

    busy = work_pending(ctx, mr) if not ctx.dry_run else ""
    if busy:
        wake_again(ctx, mr)
        raise _NoTurn(f"{mr['id']}: по MR идёт работа ({busy}) — ревью после неё")
    wt = ensure_repo(ctx.settings, gl, mr["project"], mr.get("branch", ""), ctx.log)
    if not wt:
        wake_again(ctx, mr)
        raise _NoTurn(f"{mr['id']}: не удалось получить рабочее дерево для ревью")
    return wt


def _status(out: Outcome, critical: int) -> str:
    if out.approval == "approved":
        return "approved"
    if out.posted:
        return "commented"
    if critical:
        return "blocked"  # найдено, но не опубликовано (лимит / дубль строки)
    if out.closed or out.replied or out.handed:
        return "threads"
    return "clean" if out.mode == "review" else "quiet"
