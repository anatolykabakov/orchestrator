"""Один MR от тредов до ответов. Правила — в порядке проверки:

* MR не на паузе («пока не правьте» — inbox/hold);
* лок сессии задачи на всю цепочку: между триажем и правкой не вклинится task.run; занята — MR снова в wake;
* треды — где последнее слово не моё, не подтверждение и не моё решение (queue.actionable); ответы прошлой
  попытки, оборванной после push, — сначала они (reply.flush_pending);
* чекаут ветки — до триажа: reader читает ту ветку, которую потом правит dev;
* триаж только читает: чекаут после него грязный — откат; защищённые пути тронул — стоп;
* рамки автономии — после триажа (triage.policy): модель решает «что», код — «можно ли»;
* hold в любом треде — пауза на весь MR, этим ходом ничего не правим;
* нет config/verify для репы — fix → human сразу, кодер не тратится;
* не больше gitlab_comments.max_fixes_per_mr (5) тредов за ход, остальные — следующим;
* посадка — work.land (пины, lock, стиль, сборка, repair, push с lease); сбой среды — без ответа и дедупа, повтор.
"""

from __future__ import annotations

import os

from orchestrator.core.errors import SkipItem
from orchestrator.services.vcs.repo import build_configured, repo_lock
from orchestrator.agents import prompts
from orchestrator.agents.taskctx import (
    DEV,
    lockdir,
    parent_ticket,
    repo_dir,
    repo_dir_for,
    save_session,
    session_key,
    task_session,
    tracedir,
    workspace,
)
from orchestrator.agents.inbox import core
from orchestrator.agents.inbox import hold as holds
from orchestrator.agents.inbox import split as splitter
from orchestrator.agents.inbox.gitlab.describe import describe_mr
from orchestrator.agents.inbox.gitlab.fix import commit_files, implement, land_fix
from orchestrator.agents.inbox.gitlab.models import ANSWER, FIX, HUMAN, SPLIT, Outcome
from orchestrator.agents.inbox.gitlab.queue import actionable, wake_again
from orchestrator.agents.inbox.gitlab.reply import flush_pending, hold_mr, reply_threads, save_pending
from orchestrator.agents.inbox.gitlab.report import report_mr
from orchestrator.agents.inbox.gitlab.threads import pending_key, turn
from orchestrator.agents.inbox.gitlab.triage import triage


def gitlab_comments_one(ctx, mr):
    """Вся цепочка — под локом сессии задачи: между её ходами в ту же сессию не вклинится ход другой джобы."""
    from orchestrator.core.slots import session_busy, session_chain

    if session_busy(session_key(mr), lockdir(ctx)):
        # 27.11 (ревью): сессия задачи занята task.run (часами) — не висеть на локе, держа слот; следующим прогоном
        wake_again(ctx, mr)
        raise SkipItem(f"{mr['id']}: сессия задачи занята — разберу после неё")
    with session_chain(session_key(mr), lockdir(ctx)):
        return fix_one_mr(ctx, mr)


def fix_one_mr(ctx, mr) -> dict:
    h = holds.active(ctx, mr)
    if h:
        raise SkipItem(f"{mr['id']}: на паузе по просьбе {h.get('who', '?')} — {h.get('why', '')[:80]}")
    threads = flush_pending(ctx, mr, actionable(ctx, mr))
    if not threads:
        raise SkipItem(f"{mr['id']}: нет тредов, ждущих меня")
    ctx.log.info(f"{mr['id']}: тредов, ждущих меня: {len(threads)}")

    git, eng = ctx.services.git, ctx.services.engine
    key = core.session_for(parent_ticket(mr), mr, session_key(mr))[0]
    out = Outcome()
    with repo_lock(lockdir(ctx), mr["project"]):
        wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
        repo = repo_dir(ctx, wt.path) if wt else repo_dir_for(ctx, mr["project"])

        verdicts, sid = triage(ctx, mr, threads, wt, repo, task_session(ctx, key, eng), eng)
        hold = _numbers(verdicts, holds.HOLD)
        if hold:  # «пока ничего не правьте» — пауза на весь MR, этим ходом ничего не трогаем
            return hold_mr(ctx, mr, threads[hold[0] - 1], verdicts[hold[0] - 1])
        if wt and _numbers(verdicts, FIX) and not build_configured(ctx.settings, mr["project"], wt.path):
            verdicts = _no_verify(ctx, mr, verdicts)

        fixes = _numbers(verdicts, FIX)
        out.postponed = set(fixes[core.limit(ctx, "gitlab_comments", "max_fixes_per_mr", 5) :])
        if out.postponed:  # длинный список задач qwen делает хуже; остаток — следующим прогоном, без ответа и дедупа
            wake_again(ctx, mr)
            ctx.log.info(f"{mr['id']}: правок {len(fixes)} — беру {len(fixes) - len(out.postponed)}, остальные позже")
        to_fix = [dict(v, verdict="later") if n in out.postponed else v for n, v in enumerate(verdicts, 1)]

        if wt:
            out.addressed, out.skipped, out.coder_failed, sid = implement(ctx, mr, wt, threads, to_fix, repo, sid, eng)
            if out.coder_failed:
                wake_again(ctx, mr)
            out.pushed, out.sha, out.env_failed, sid = land_fix(ctx, mr, wt, threads, out.addressed, repo, sid, eng)
            out.landed = out.pushed or (ctx.dry_run and bool(out.sha))
            if out.pushed and not ctx.dry_run:  # правка в ветке — ответы по ней переживут обрыв хода
                out.files = commit_files(wt.path)
                save_pending(ctx, mr, threads, out.addressed, out.sha)
            out.splits = _split(ctx, mr, wt, verdicts, repo, sid, eng, out.pushed)
        _keep_session(ctx, mr, key, sid, eng)
    out.status = _status(out, fixes)

    out.desc_done = describe_mr(ctx, mr, verdicts, out, sid, eng)  # до ответов: ответ упоминает правку описания
    count, links = reply_threads(ctx, mr, threads, verdicts, out)
    if not ctx.dry_run:
        ctx.ledger.set_state(pending_key(mr), "")  # ответы разосланы
    report_mr(ctx, mr, links, out)
    ctx.log.info(
        f"{mr['id']}: {out.status} fix={count[FIX]} answer={count[ANSWER]} human={count[HUMAN]} "
        f"ignore={count['skip']} ответов={count['posted']}"
    )
    return {
        "mr": mr["id"],
        "status": out.status,
        "fixed": count[FIX],
        "answered": count[ANSWER],
        "human": count[HUMAN],
        "skipped": count["skip"],
        "pushed": out.pushed,
        "replied": count["posted"],
    }


def _numbers(verdicts, kind) -> list[int]:
    """Номера тредов (с 1) с вердиктом kind."""
    return [n for n, v in enumerate(verdicts, 1) if v["verdict"] == kind]


def _no_verify(ctx, mr, verdicts) -> list[dict]:
    """Нет config/verify для репы — fix → human сразу: без проверки сборки правка всё равно откатится при посадке
    (26.11 bag-player-cpp!130: 4 хода кодера, ~1 ч, 18 правок в мусор и «правка не легла» без причины)."""
    why = f"нет verify для {mr['project']} (config/verify) — правку не делал: без проверки сборки не пушу"
    ctx.log.info(f"{mr['id']}: {why}")
    return [dict(v, verdict=HUMAN, why=why) if v["verdict"] == FIX else v for v in verdicts]


def _split(ctx, mr, wt, verdicts, repo, sid, eng, pushed) -> dict:
    """Разделение MR — после правок (режем уже поправленную голову), одно за прогон → {n: итог}."""
    git = ctx.services.git
    split = _numbers(verdicts, SPLIT)
    if not split:
        return {}
    if pushed:
        wt.remote_sha = git.rev_parse(wt.path, "HEAD")  # lease — от нашей только что запушенной правки

    def fixer(files, log):
        prompt = prompts.render(
            "gitlab_comments.split_fix", repo=repo, files="\n".join(f"- {f}" for f in files), log=log
        )
        data, _ = turn(ctx, prompt, sid=sid, agent=DEV, tag="split", eng=eng)
        return isinstance(data, dict) and bool(data.get("done")) and git.dirty(wt.path)

    n = split[0]
    result = splitter.run(ctx, mr, wt, verdicts[n - 1], fixer=fixer)
    ctx.log.info(f"split {mr['id']}: {result}")
    return {n: result}


def _keep_session(ctx, mr, key, sid, eng) -> None:
    """Сессия задачи — в ledger; dry — только транскрипт (сессию с откатанной правкой не пишем)."""
    if not sid:
        return
    if ctx.dry_run:
        eng.dump_session(sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-fixcomments-{ctx.run_id}.md"))
        ctx.log.info(f"[dry] сессия {eng.name} {sid}")
    else:
        save_session(ctx, key, sid, "fixcomments", eng)
    ctx.ledger.audit("gitlab_comments.session", mr["id"], "ok", sid, run_id=ctx.run_id)


def _status(out: Outcome, fixes: list[int]) -> str:
    if out.coder_failed:
        return "coder_failed"
    if out.pushed:
        return "pushed"
    if out.env_failed:
        return "env_failed"
    if out.landed:
        return "would_push"  # dry: зелёная, патч в traces
    if out.addressed:
        return "not_landed"
    return "nothing_addressed" if fixes else "triaged"  # правок нет: ответы, human, ignore
