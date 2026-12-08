"""Один MR от тредов до ответов. Правила — в порядке проверки:

  * MR не на паузе («пока не правьте» — inbox/hold);
  * лок сессии задачи на всю цепочку: между триажем и правкой не вклинится task.run; занята — MR снова в wake;
  * треды — где последнее слово не моё, не подтверждение и не моё решение (queue._actionable); ответы прошлой
    попытки, оборванной после push, — сначала они (reply._flush_pending);
  * чекаут ветки — до триажа: reader читает ту ветку, которую потом правит dev;
  * триаж только читает: чекаут после него грязный — откат; защищённые пути тронул — стоп;
  * рамки автономии — после триажа (triage._policy): модель решает «что», код — «можно ли»;
  * hold в любом треде — пауза на весь MR, этим ходом ничего не правим;
  * нет config/verify для репы — fix → human сразу, кодер не тратится;
  * не больше gitlab_comments.max_fixes_per_mr (5) тредов за ход, остальные — следующим;
  * посадка — work.land (пины, lock, стиль, сборка, repair, push с lease); сбой среды — без ответа и дедупа, повтор.
"""

from __future__ import annotations

import os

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
from orchestrator.agents.inbox.gitlab.describe import _describe
from orchestrator.agents.inbox.gitlab.fix import _commit_files, _commit_msg, _land, _untrack_ignored, fix_turn
from orchestrator.agents.inbox.gitlab.models import ANSWER, FIX, HUMAN, SPLIT, _Landed
from orchestrator.agents.inbox.gitlab.queue import _actionable, _wake_again
from orchestrator.agents.inbox.gitlab.reply import _flush_pending, _hold, _reply_threads, _save_pending
from orchestrator.agents.inbox.gitlab.report import _report
from orchestrator.agents.inbox.gitlab.threads import _origin, _pending_key, _turn
from orchestrator.agents.inbox.gitlab.triage import _cached_verdicts, _policy, _store_verdicts, triage_turn


def gitlab_comments_one(ctx, mr):
    """Треды MR, ждущие меня → триаж → правка → описание → ответы. Вся цепочка — под локом сессии задачи:
    между её ходами в ту же сессию не вклинится ход другой джобы (архитектура c)."""
    from orchestrator.core.slots import session_busy, session_chain

    if session_busy(session_key(mr), lockdir(ctx)):
        # 27.11 (ревью): сессия задачи занята task.run (часами) — не висеть на локе, держа слот; следующим прогоном
        _wake_again(ctx, mr)
        raise SkipItem(f"{mr['id']}: сессия задачи занята — разберу после неё")
    with session_chain(session_key(mr), lockdir(ctx)):
        return _gitlab_comments_one(ctx, mr)


def _gitlab_comments_one(ctx, mr):
    git = ctx.services.git
    h = holds.active(ctx, mr)
    if h:
        raise SkipItem(f"{mr['id']}: на паузе по просьбе {h.get('who', '?')} — {h.get('why', '')[:80]}")
    threads = _flush_pending(ctx, mr, _actionable(ctx, mr))
    if not threads:
        raise SkipItem(f"{mr['id']}: нет тредов, ждущих меня")
    key, _ = core.session_for(parent_ticket(mr), mr, session_key(mr))
    eng = ctx.services.engine
    addressed, skipped = {}, {}
    coder_failed = False
    with repo_lock(lockdir(ctx), mr["project"]):
        # ветка MR — в постоянном чекауте внутри workspace ДО триажа: модель читает код там
        wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
        repo = repo_dir(ctx, wt.path) if wt else repo_dir_for(ctx, mr["project"])
        sid0 = task_session(ctx, key, eng)
        cached = _cached_verdicts(ctx, mr, threads) if sid0 else None
        if cached:  # прошлая попытка сорвалась не на модели (push/прокси/сборка), треды не менялись
            verdicts, sid = cached, sid0
            ctx.log.info(f"{mr['id']}: триаж из прошлой попытки (новых реплик нет) — сразу к правке")
        else:
            from orchestrator.agents.taskctx import protected_check, protected_snapshot

            guard = protected_snapshot(ctx)
            verdicts, sid = triage_turn(ctx, mr, threads, repo, sid0, eng)
            protected_check(ctx, guard, f"триаж {mr['id']}", allow=wt.path if wt else "")
            _store_verdicts(ctx, mr, threads, verdicts)
        verdicts = [_policy(ctx, mr, t, v) for t, v in zip(threads, verdicts)]  # рамки автономии (inbox/act)
        if wt and git.dirty(wt.path):  # триаж только читает: что-то изменил — не в коммит
            ctx.log.info(f"{mr['id']}: после триажа чекаут грязный — откатываю")
            discard(wt.path, "HEAD")
        hold_n = next((n for n, v in enumerate(verdicts, 1) if v["verdict"] == holds.HOLD), 0)
        if hold_n:  # «пока ничего не правьте» — пауза на весь MR, этим ходом ничего не трогаем
            return _hold(ctx, mr, threads[hold_n - 1], verdicts[hold_n - 1])
        for t, v in zip(threads, verdicts):
            ctx.log.info(f"триаж {_origin(mr, t['id'])}: {v['verdict']} {(v['task'] or v.get('why', ''))[:100]}")
        if wt and any(v["verdict"] == FIX for v in verdicts):
            from orchestrator.services.vcs.repo import build_configured

            if not build_configured(ctx.settings, mr["project"], wt.path):
                # 26.11 (ревью сессий bag-player-cpp!130): без verify правка всё равно откатывается при посадке —
                # 4 хода кодера (~1 ч, 18 правок) в мусор, и «правка не легла» без причины. Сразу человеку, с причиной
                why = f"нет verify для {mr['project']} (config/verify) — правку не делал: без проверки сборки не пушу"
                ctx.log.info(f"{mr['id']}: {why}")
                verdicts = [dict(v, verdict=HUMAN, why=why) if v["verdict"] == FIX else v for v in verdicts]
        # не больше max_fixes_per_mr правок за ход кодера (как autofix orchestra): длинный список задач
        # qwen делает хуже, а лишние треды не теряются — следующий прогон возьмёт их (без ответа и дедупа)
        fix_ns = [n for n, v in enumerate(verdicts, 1) if v["verdict"] == FIX]
        postponed = set(fix_ns[core.limit(ctx, "gitlab_comments", "max_fixes_per_mr", 5) :])
        if postponed:
            _wake_again(ctx, mr)  # остаток правок — следующим прогоном, не ждать полного обхода
            ctx.log.info(
                f"{mr['id']}: правок {len(fix_ns)} — беру {len(fix_ns) - len(postponed)}, "
                f"остальные {len(postponed)} в следующий прогон"
            )
        to_fix = [dict(v, verdict="later") if n in postponed else v for n, v in enumerate(verdicts, 1)]
        untracked = _untrack_ignored(ctx, wt.path, to_fix) if wt else {}
        if wt and any(v["verdict"] == FIX for v in to_fix):
            addressed, skipped, sid = fix_turn(ctx, mr, threads, to_fix, repo, sid, eng)
            if addressed is None:
                coder_failed, addressed = True, {}
                ctx.log.warn(f"{mr['id']}: кодер не ответил — треды на правку повторю в следующий прогон")
                _wake_again(ctx, mr)
            for n, why in skipped.items():
                ctx.log.info(f"фикс #{n} пропущен: {why[:120]}")
        if not coder_failed:
            for n, done in untracked.items():  # git rm --cached сделал оркестратор — пункт закрыт им
                addressed[n] = "; ".join(x for x in (done, addressed.get(n, "")) if x)
                skipped.pop(n, None)
        box = {"sid": sid}
        repair = work.repairer(ctx, eng, box, repo, "fix-repair", mr["project"], wt.path) if wt else None
        infra_key = f"land.infra.{mr['id']}"
        if not ctx.dry_run:
            ctx.ledger.set_state(infra_key, "")  # причина красной — только этой посадки
        pushed, sha = (
            _land(ctx, mr, wt, bool(addressed), _commit_msg(threads, addressed), repair=repair) if wt else (False, "")
        )
        # среда сборки упала — треды не помечаются, правку повторит обычный прогон (не будим: среду чинят не за минуту)
        env_failed = "" if pushed else ctx.ledger.get_state(infra_key, "") or ""
        sid = box["sid"]
        # разделение MR — после правок (режем уже поправленную голову), одно за прогон
        splits = {}
        split_n = next((n for n, v in enumerate(verdicts, 1) if v["verdict"] == SPLIT), 0)
        if split_n and wt:
            if pushed:
                wt.remote_sha = git.rev_parse(wt.path, "HEAD")  # lease — от нашей только что запушенной правки

            def fixer(files, log, sid0=sid):
                prompt = prompts.render(
                    "gitlab_comments.split_fix", repo=repo, files="\n".join(f"- {f}" for f in files), log=log
                )
                data, _ = _turn(ctx, prompt, sid=sid0, agent=DEV, tag="split", eng=eng)
                return isinstance(data, dict) and bool(data.get("done")) and git.dirty(wt.path)

            splits[split_n] = splitter.run(ctx, mr, wt, verdicts[split_n - 1], fixer=fixer)
            ctx.log.info(f"split {mr['id']}: {splits[split_n]}")
        if pushed and not ctx.dry_run:  # правка в ветке — ответы по ней переживут обрыв хода (_flush_pending)
            _save_pending(ctx, mr, threads, addressed, sha)
        if sid:
            if ctx.dry_run:  # сессию с откатанной правкой в ledger не пишем — только транскрипт
                eng.dump_session(sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-fixcomments-{ctx.run_id}.md"))
                ctx.log.info(f"[dry] сессия {eng.name} {sid}")
            else:
                save_session(ctx, key, sid, "fixcomments", eng)
            ctx.ledger.audit("gitlab_comments.session", mr["id"], "ok", sid, run_id=ctx.run_id)
    r = _Landed(sha, pushed or (ctx.dry_run and bool(sha)), addressed, skipped, postponed, splits, coder_failed)
    r.env_failed = env_failed if wt else ""
    if wt and pushed and not ctx.dry_run:
        r.files = _commit_files(wt.path)
    # описание — до ответов: ответ упоминает правку описания, только если она реально прошла
    r.desc_done = _describe(ctx, mr, verdicts, r, sid, eng)
    count, links = _reply_threads(ctx, mr, threads, verdicts, r)
    if not ctx.dry_run:
        ctx.ledger.set_state(_pending_key(mr), "")  # ответы разосланы
    _report(ctx, mr, links, r)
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
