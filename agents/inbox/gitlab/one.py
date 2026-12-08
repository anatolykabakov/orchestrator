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
from dataclasses import dataclass, field

from orchestrator.core.errors import SkipItem
from orchestrator.services.vcs.repo import repo_lock
from orchestrator.services.vcs.repo import discard
from orchestrator.agents import prompts, work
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
from orchestrator.agents.inbox.gitlab.fix import commit_files, commit_msg, land, untrack_ignored, fix_turn
from orchestrator.agents.inbox.gitlab.models import ANSWER, FIX, HUMAN, SPLIT, Landed
from orchestrator.agents.inbox.gitlab.queue import actionable, wake_again
from orchestrator.agents.inbox.gitlab.reply import flush_pending, hold_mr, reply_threads, save_pending
from orchestrator.agents.inbox.gitlab.report import report_mr
from orchestrator.agents.inbox.gitlab.threads import origin, pending_key, turn
from orchestrator.agents.inbox.gitlab.triage import cached_verdicts, policy, store_verdicts, triage_turn


def gitlab_comments_one(ctx, mr):
    """Треды MR, ждущие меня → триаж → правка → описание → ответы. Вся цепочка — под локом сессии задачи:
    между её ходами в ту же сессию не вклинится ход другой джобы (архитектура c)."""
    from orchestrator.core.slots import session_busy, session_chain

    if session_busy(session_key(mr), lockdir(ctx)):
        # 27.11 (ревью): сессия задачи занята task.run (часами) — не висеть на локе, держа слот; следующим прогоном
        wake_again(ctx, mr)
        raise SkipItem(f"{mr['id']}: сессия задачи занята — разберу после неё")
    with session_chain(session_key(mr), lockdir(ctx)):
        return _gitlab_comments_one(ctx, mr)


@dataclass
class _Run:
    """Один MR за ход: что разбираем, где и в какой сессии (sid обновляют ходы триажа, правки и починки)."""

    mr: dict
    threads: list
    key: str
    eng: object
    wt: object = None
    repo: str = ""
    sid: str = ""
    pushed: bool = False  # push посадки прошёл (сырой итог work.land)
    verdicts: list = field(default_factory=list)


def _gitlab_comments_one(ctx, mr):
    run = _Run(mr, _threads(ctx, mr), core.session_for(parent_ticket(mr), mr, session_key(mr))[0], ctx.services.engine)
    with repo_lock(lockdir(ctx), mr["project"]):
        _checkout(ctx, run)
        _triage(ctx, run)
        hold_n = next((n for n, v in enumerate(run.verdicts, 1) if v["verdict"] == holds.HOLD), 0)
        if hold_n:  # «пока ничего не правьте» — пауза на весь MR, этим ходом ничего не трогаем
            return hold_mr(ctx, mr, run.threads[hold_n - 1], run.verdicts[hold_n - 1])
        _need_verify(ctx, run)
        r = _fix(ctx, run)
        _land_fix(ctx, run, r)
        r.splits = _split(ctx, run)
        _keep(ctx, run, r)
    return _answer(ctx, run, r)


def _threads(ctx, mr) -> list:
    """Треды, ждущие меня; MR на паузе или ждать нечего — SkipItem. Ответы оборванной после push попытки — первыми."""
    h = holds.active(ctx, mr)
    if h:
        raise SkipItem(f"{mr['id']}: на паузе по просьбе {h.get('who', '?')} — {h.get('why', '')[:80]}")
    threads = flush_pending(ctx, mr, actionable(ctx, mr))
    if not threads:
        raise SkipItem(f"{mr['id']}: нет тредов, ждущих меня")
    return threads


def _checkout(ctx, run: _Run) -> None:
    """Ветка MR — в постоянном чекауте внутри workspace ДО триажа: модель читает код там."""
    git = ctx.services.git
    run.wt = git.prepared_checkout(run.mr["project"], run.mr.get("branch", "")) if git else None
    run.repo = repo_dir(ctx, run.wt.path) if run.wt else repo_dir_for(ctx, run.mr["project"])


def _triage(ctx, run: _Run) -> None:
    """Вердикты по тредам: из прошлой попытки (треды не менялись) или ход reader; затем рамки автономии.
    Триаж только читает: защищённые пути тронул — стоп, чекаут грязный — откат."""
    mr, wt = run.mr, run.wt
    sid0 = task_session(ctx, run.key, run.eng)
    cached = cached_verdicts(ctx, mr, run.threads) if sid0 else None
    if cached:  # прошлая попытка сорвалась не на модели (push/прокси/сборка), треды не менялись
        verdicts, run.sid = cached, sid0
        ctx.log.info(f"{mr['id']}: триаж из прошлой попытки (новых реплик нет) — сразу к правке")
    else:
        from orchestrator.agents.taskctx import protected_check, protected_snapshot

        guard = protected_snapshot(ctx)
        verdicts, run.sid = triage_turn(ctx, mr, run.threads, run.repo, sid0, run.eng)
        protected_check(ctx, guard, f"триаж {mr['id']}", allow=wt.path if wt else "")
        store_verdicts(ctx, mr, run.threads, verdicts)
    run.verdicts = [policy(ctx, mr, t, v) for t, v in zip(run.threads, verdicts)]  # рамки автономии (inbox/act)
    if wt and ctx.services.git.dirty(wt.path):  # триаж только читает: что-то изменил — не в коммит
        ctx.log.info(f"{mr['id']}: после триажа чекаут грязный — откатываю")
        discard(wt.path, "HEAD")
    for t, v in zip(run.threads, run.verdicts):
        ctx.log.info(f"триаж {origin(mr, t['id'])}: {v['verdict']} {(v['task'] or v.get('why', ''))[:100]}")


def _need_verify(ctx, run: _Run) -> None:
    """Нет config/verify для репы — fix → human сразу: без проверки сборки правка всё равно откатится при посадке
    (26.11 bag-player-cpp!130: 4 хода кодера, ~1 ч, 18 правок в мусор и «правка не легла» без причины)."""
    from orchestrator.services.vcs.repo import build_configured

    mr = run.mr
    if not run.wt or not any(v["verdict"] == FIX for v in run.verdicts):
        return
    if build_configured(ctx.settings, mr["project"], run.wt.path):
        return
    why = f"нет verify для {mr['project']} (config/verify) — правку не делал: без проверки сборки не пушу"
    ctx.log.info(f"{mr['id']}: {why}")
    run.verdicts = [dict(v, verdict=HUMAN, why=why) if v["verdict"] == FIX else v for v in run.verdicts]


def _fix(ctx, run: _Run) -> Landed:
    """Правка: не больше max_fixes_per_mr тредов за ход (длинный список qwen делает хуже; остаток — следующим
    прогоном, без ответа и дедупа), git rm --cached для файлов из .gitignore — сам, остальное — ход dev."""
    mr, wt = run.mr, run.wt
    fix_ns = [n for n, v in enumerate(run.verdicts, 1) if v["verdict"] == FIX]
    postponed = set(fix_ns[core.limit(ctx, "gitlab_comments", "max_fixes_per_mr", 5) :])
    if postponed:
        wake_again(ctx, mr)  # остаток правок — следующим прогоном, не ждать полного обхода
        ctx.log.info(
            f"{mr['id']}: правок {len(fix_ns)} — беру {len(fix_ns) - len(postponed)}, "
            f"остальные {len(postponed)} в следующий прогон"
        )
    to_fix = [dict(v, verdict="later") if n in postponed else v for n, v in enumerate(run.verdicts, 1)]
    untracked = untrack_ignored(ctx, wt.path, to_fix) if wt else {}
    r = Landed(postponed=postponed)
    if wt and any(v["verdict"] == FIX for v in to_fix):
        addressed, r.skipped, run.sid = fix_turn(ctx, mr, run.threads, to_fix, run.repo, run.sid, run.eng)
        if addressed is None:
            r.coder_failed = True
            ctx.log.warn(f"{mr['id']}: кодер не ответил — треды на правку повторю в следующий прогон")
            wake_again(ctx, mr)
        r.addressed = addressed or {}
        for n, why in r.skipped.items():
            ctx.log.info(f"фикс #{n} пропущен: {why[:120]}")
    if not r.coder_failed:
        for n, done in untracked.items():  # git rm --cached сделал оркестратор — пункт закрыт им
            r.addressed[n] = "; ".join(x for x in (done, r.addressed.get(n, "")) if x)
            r.skipped.pop(n, None)
    return r


def _land_fix(ctx, run: _Run, r: Landed) -> None:
    """Посадка — work.land (пины, lock, стиль, сборка, ход починки, push с lease). Среда сборки упала — треды не
    помечаются, правку повторит обычный прогон (не будим: среду чинят не за минуту)."""
    mr, wt = run.mr, run.wt
    if not wt:
        return
    box = {"sid": run.sid}
    repair = work.repairer(ctx, run.eng, box, run.repo, "fix-repair", mr["project"], wt.path)
    infra_key = f"land.infra.{mr['id']}"
    if not ctx.dry_run:
        ctx.ledger.set_state(infra_key, "")  # причина красной — только этой посадки
    run.pushed, r.sha = land(ctx, mr, wt, bool(r.addressed), commit_msg(run.threads, r.addressed), repair=repair)
    r.landed = run.pushed or (ctx.dry_run and bool(r.sha))
    r.env_failed = "" if run.pushed else ctx.ledger.get_state(infra_key, "") or ""
    run.sid = box["sid"]
    if run.pushed and not ctx.dry_run:
        r.files = commit_files(wt.path)


def _split(ctx, run: _Run) -> dict:
    """Разделение MR — после правок (режем уже поправленную голову), одно за прогон."""
    git, wt = ctx.services.git, run.wt
    split_n = next((n for n, v in enumerate(run.verdicts, 1) if v["verdict"] == SPLIT), 0)
    if not (split_n and wt):
        return {}
    if run.pushed:
        wt.remote_sha = git.rev_parse(wt.path, "HEAD")  # lease — от нашей только что запушенной правки

    def fixer(files, log, sid0=run.sid):
        prompt = prompts.render(
            "gitlab_comments.split_fix", repo=run.repo, files="\n".join(f"- {f}" for f in files), log=log
        )
        data, _ = turn(ctx, prompt, sid=sid0, agent=DEV, tag="split", eng=run.eng)
        return isinstance(data, dict) and bool(data.get("done")) and git.dirty(wt.path)

    out = splitter.run(ctx, run.mr, wt, run.verdicts[split_n - 1], fixer=fixer)
    ctx.log.info(f"split {run.mr['id']}: {out}")
    return {split_n: out}


def _keep(ctx, run: _Run, r: Landed) -> None:
    """Правка в ветке — ответы по ней переживут обрыв хода (flush_pending); сессия — в ledger (dry — транскрипт)."""
    if run.pushed and not ctx.dry_run:
        save_pending(ctx, run.mr, run.threads, r.addressed, r.sha)
    if not run.sid:
        return
    if ctx.dry_run:  # сессию с откатанной правкой в ledger не пишем — только транскрипт
        run.eng.dump_session(run.sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-fixcomments-{ctx.run_id}.md"))
        ctx.log.info(f"[dry] сессия {run.eng.name} {run.sid}")
    else:
        save_session(ctx, run.key, run.sid, "fixcomments", run.eng)
    ctx.ledger.audit("gitlab_comments.session", run.mr["id"], "ok", run.sid, run_id=ctx.run_id)


def _answer(ctx, run: _Run, r: Landed) -> dict:
    """Описание MR — до ответов (ответ упоминает правку описания, только если она прошла), ответы, отчёт."""
    mr = run.mr
    r.desc_done = describe_mr(ctx, mr, run.verdicts, r, run.sid, run.eng)
    count, links = reply_threads(ctx, mr, run.threads, run.verdicts, r)
    if not ctx.dry_run:
        ctx.ledger.set_state(pending_key(mr), "")  # ответы разосланы
    report_mr(ctx, mr, links, r)
    pushed = run.pushed
    ctx.log.info(
        f"fix {mr['id']}: fix={count[FIX]} answer={count[ANSWER]} human={count[HUMAN]} ignore={count['skip']} "
        f"ответов={count['posted']} push={'да' if pushed else 'нет'}"
    )
    return {
        "mr": mr["id"],
        "fixed": count[FIX],
        "answered": count[ANSWER],
        "human": count[HUMAN],
        "skipped": count["skip"],
        "pushed": pushed,
        "replied": count["posted"],
    }
