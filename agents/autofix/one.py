"""Один MR от тредов до ответов. Правила — в порядке проверки:

* MR не на паузе («пока не правьте» — agents/shared/hold);
* лок сессии задачи на всю цепочку: между триажем и правкой не вклинится task.run; занята — MR снова в wake;
* треды — где последнее слово не моё, не подтверждение и не моё решение (queue.actionable); ответы прошлой
  попытки, оборванной после push, — сначала они (reply.flush_pending);
* чекаут ветки — до триажа: reader читает ту ветку, которую потом правит dev;
* триаж только читает: чекаут после него грязный — откат; защищённые пути тронул — стоп;
* рамки автономии — после триажа (triage.policy): модель решает «что», код — «можно ли»;
* hold в любом треде — пауза на весь MR, этим ходом ничего не правим;
* нет config/verify для репы — fix → human сразу, кодер не тратится;
* не больше gitlab_comments.max_fixes_per_mr (5) тредов за ход, остальные — следующим;
* есть что править — ветка сначала на свежий target (gitlab_comments.rebase): проверяем код таким, каким он
  вольётся; конфликт — rebase --abort, правим ветку как есть (механически сливаются только lockfile'ы);
* посадка — work.land (пины, lock, стиль, сборка, repair, push с lease); сбой среды — без ответа и дедупа, повтор.
"""

from __future__ import annotations

import os

from orchestrator.core.errors import SkipItem
from orchestrator.core.services.vcs.repo import discard, repo_lock
from orchestrator.agents.shared.verify import ensure_verify
from orchestrator.agents.shared import prompts
from orchestrator.agents.shared.session import (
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
from orchestrator.agents.shared import inbox
from orchestrator.agents.shared import hold as holds
from orchestrator.agents.shared import split as splitter
from orchestrator.agents.autofix.describe import describe_mr, open_tickets
from orchestrator.agents.autofix.fix import commit_files, implement, land_fix
from orchestrator.agents.autofix.models import ANSWER, FIX, HUMAN, SPLIT, Outcome, Verdict
from orchestrator.agents.autofix.queue import actionable, wake_again
from orchestrator.agents.autofix.reply import flush_pending, hold_mr, reply_threads, save_pending
from orchestrator.agents.autofix.report import report_mr
from orchestrator.agents.autofix.threads import pending_key, turn
from orchestrator.agents.autofix.triage import triage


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
    key = inbox.session_for(parent_ticket(mr), mr, session_key(mr))[0]
    out = Outcome()
    with repo_lock(lockdir(ctx), mr["project"]):
        wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
        repo = repo_dir(ctx, wt.path) if wt else repo_dir_for(ctx, mr["project"])

        verdicts, sid = triage(ctx, mr, threads, wt, repo, task_session(ctx, key, eng), eng)
        hold = _of(verdicts, holds.HOLD)
        if hold:  # «пока ничего не правьте» — пауза на весь MR, этим ходом ничего не трогаем
            return hold_mr(ctx, mr, hold[0])
        if wt and _of(verdicts, FIX) and not ensure_verify(ctx, mr["project"], wt.path):
            verdicts = _no_verify(ctx, mr, verdicts)

        fixes = _of(verdicts, FIX)
        out.postponed = {v.n for v in fixes[inbox.limit(ctx, "gitlab_comments", "max_fixes_per_mr", 5) :]}
        if out.postponed:  # длинный список задач qwen делает хуже; остаток — следующим прогоном, без ответа и дедупа
            wake_again(ctx, mr)
            ctx.log.info(f"{mr['id']}: правок {len(fixes)} — беру {len(fixes) - len(out.postponed)}, остальные позже")
        to_fix = [v.but(verdict="later") if v.n in out.postponed else v for v in verdicts]

        if wt and fixes:
            out.rebase = _rebase(ctx, mr, wt)
        if wt:
            out.addressed, out.skipped, out.coder_failed, sid = implement(ctx, mr, wt, to_fix, repo, sid, eng)
            if out.coder_failed:
                wake_again(ctx, mr)
            out.pushed, out.sha, out.env_failed, sid = land_fix(ctx, mr, wt, verdicts, out.addressed, repo, sid, eng)
            out.landed = out.pushed or (ctx.dry_run and bool(out.sha))
            if out.pushed and not ctx.dry_run:  # правка в ветке — ответы по ней переживут обрыв хода
                out.files = commit_files(wt.path)
                save_pending(ctx, mr, verdicts, out.addressed, out.sha)
            if _rebased(out.rebase) and not out.pushed:  # rebase без правки не пушим — split режет исходную ветку
                discard(wt.path, wt.remote_sha)
            out.splits = _split(ctx, mr, wt, verdicts, repo, sid, eng, out.pushed)
        _keep_session(ctx, mr, key, sid, eng)
    out.status = _status(out, fixes)

    verdicts = open_tickets(ctx, mr, verdicts)  # задачи по просьбам в тредах — до описания: в нём их ссылки
    out.desc_done = describe_mr(ctx, mr, verdicts, out, sid, eng)  # до ответов: ответ упоминает правку описания
    count, links = reply_threads(ctx, mr, verdicts, out)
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


def _of(verdicts: list[Verdict], kind: str) -> list[Verdict]:
    return [v for v in verdicts if v.verdict == kind]


def _rebase(ctx, mr, wt) -> str:
    """Ветка — на свежий target до правки: кодер правит, а сборка проверяет код таким, каким он вольётся.
    Конфликт — rebase --abort (lockfile'ы сливаются механически, код — никогда), правим ветку как есть.
    Push и так с lease на зафетченный sha — переписанную историю это не меняет. → что вышло ('' — не нужен)."""
    from orchestrator.core.services.vcs.repo import git as run_git

    if not ctx.settings.get("gitlab_comments.rebase", True):
        return ""
    git = ctx.services.git
    target = mr.get("target") or ctx.services.gitlab.default_branch(mr["project"])
    tsha = git.fetch_ref(wt, target)
    if not tsha:
        ctx.log.warn(f"{mr['id']}: не зафетчился {target} — правлю без rebase")
        return f"не зафетчился {target}"
    if run_git(wt.path, "merge-base", "--is-ancestor", tsha, "HEAD").returncode == 0:
        return ""  # уже на свежем target
    ok, note = git.rebase_onto(wt, tsha)
    if ok and note.startswith("0 коммит"):  # всё из MR уже в target — ветку не трогаем, разберётся человек
        discard(wt.path, wt.remote_sha)
        note, ok = "после rebase в ветке не осталось коммитов", False
    ctx.log.info(f"{mr['id']}: rebase на {target}: {note}" if ok else f"{mr['id']}: без rebase на {target}: {note}")
    return note if ok else f"без rebase: {note}"


def _rebased(note: str) -> bool:
    """Итог _rebase → ветка переписана (не '' «не нужен», не «без rebase», не «не зафетчился»)."""
    return bool(note) and not note.startswith(("без rebase", "не зафетчился"))


def _no_verify(ctx, mr, verdicts: list[Verdict]) -> list[Verdict]:
    """Нет config/verify для репы — fix → human сразу: без проверки сборки правка всё равно откатится при посадке
    (26.11 bag-player-cpp!130: 4 хода кодера, ~1 ч, 18 правок в мусор и «правка не легла» без причины)."""
    why = f"нет verify для {mr['project']} (config/verify) — правку не делал: без проверки сборки не пушу"
    ctx.log.info(f"{mr['id']}: {why}")
    return [v.but(verdict=HUMAN, why=why) if v.verdict == FIX else v for v in verdicts]


def _split(ctx, mr, wt, verdicts, repo, sid, eng, pushed) -> dict:
    """Разделение MR — после правок (режем уже поправленную голову), одно за прогон → {n: итог}."""
    git = ctx.services.git
    split = _of(verdicts, SPLIT)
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

    v = split[0]
    result = splitter.run(ctx, mr, wt, {"paths": v.paths, "title": v.title, "body": v.body}, fixer=fixer)
    ctx.log.info(f"split {mr['id']}: {result}")
    return {v.n: result}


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


def _status(out: Outcome, fixes: list[Verdict]) -> str:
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
