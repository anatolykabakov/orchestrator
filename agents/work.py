"""work — общий исполнитель «сделай» для юзкейсов: ход в сессии задачи и посадка правки.

Им пользуются gitlab_comments (правки по тредам ревью), jira_comments (`work` из комментариев тикета) и
дальше inbox (docs/inbox_restructure_plan.md). Промпты остаются у юзкейсов: сюда приходит уже готовый текст,
work отвечает только за механику —
  turn          — ход модели в сессии (run_json), ответ — dict или None, если не разобран;
  parse_report  — {addressed, skipped} хода правки → ({n: {summary, result}}, {n: reason});
  land          — правка в чекауте ветки MR → lock-файлы → стиль → сборка → коммит → push с lease
                  (dry: патч в traces и откат);
  execute       — работа целиком по одному MR (лок репы, чекаут, ход orc-dev, посадка) или на чтение
                  без MR (ход orc-reader).
"""

from __future__ import annotations

import os
from contextlib import ExitStack

from ..core.errors import SkipItem
from ..services import repo_lock
from ..services.repo import discard, dry_patch, land_check
from .taskctx import DEV, READER, lockdir, mark_seen, repo_dir, session_key, tracedir, workspace


def turn(ctx, eng, prompt: str, sid: str, agent: str, tag: str):
    """Ход модели в сессии → (dict | None, sid). None — ответ не JSON-объект (ход сорвался)."""
    data, new = eng.run_json(prompt, cwd=workspace(ctx), resume=sid, agent=agent,
                             stream_path=os.path.join(tracedir(ctx), f"oc-{tag}-{ctx.run_id}.jsonl"))
    return (data if isinstance(data, dict) else None), (new or sid)


def parse_report(data: dict) -> tuple[dict, dict]:
    """{addressed: [{n, summary, result}], skipped: [{n, reason}]} → ({n: {summary, result}}, {n: reason})."""
    done, skipped = {}, {}
    for it in (data or {}).get("addressed") or []:
        try:
            done[int(str(it.get("n", "")).lstrip("#"))] = {"summary": str(it.get("summary") or "").strip(),
                                                            "result": str(it.get("result") or "").strip()}
        except ValueError:
            continue
    for it in (data or {}).get("skipped") or []:
        try:
            skipped[int(str(it.get("n", "")).lstrip("#"))] = str(it.get("reason") or "").strip()
        except ValueError:
            continue
    return done, skipped


def land(ctx, mr, wt, want_fix, message="fix: address review comments"):
    """Правка модели в чекауте → сборка → коммит+push (live) | патч в traces и откат (dry).
    → (pushed, sha). dry: sha='<sha>' при непустой зелёной правке — для показа ответов."""
    git = ctx.services.git
    if not git.dirty(wt.path):
        if want_fix:
            ctx.log.info(f"{mr['id']}: кодер отчитался о правке, но файлы не изменены — к человеку")
        return False, ""
    if not want_fix:  # правил, но ничего не addressed — не пушим непрошеное
        ctx.log.info(f"{mr['id']}: правки без addressed — откатываю")
        discard(wt.path, "HEAD")
        return False, ""
    why = land_check(ctx.settings, mr["project"], wt.path, ctx.log)
    if why.startswith("кодер правил lock"):
        ctx.log.info(f"{mr['id']}: {why}, к человеку")
        return False, ""
    if ctx.dry_run:
        dest = os.path.join(tracedir(ctx), f"oc-fixdiff-{ctx.run_id}.patch")
        dry_patch(wt.path, dest)
        ctx.log.info(f"[dry] правка → {dest}; сборка {'КРАСНАЯ' if why else 'зелёная'}; откатил")
        return False, ("" if why else "<sha>")
    if why:
        ctx.log.info(f"{mr['id']}: {why} — НЕ пушу, откатываю, к человеку")
        discard(wt.path, "HEAD")
        return False, ""
    git.commit_all(wt, message)
    if not ctx.acting("push branch", mr["id"]):
        return False, ""
    if not git.push_with_lease(wt, mr.get("branch", "")):
        raise SkipItem(f"{mr['id']}: push не удался")
    head = git.rev_parse(wt.path, "HEAD")
    mark_seen(ctx, session_key(mr), mr["id"], head)  # свой пуш — не «коммиты не от тебя»
    return True, head[:12]


def execute(ctx, eng, sid: str, mr: dict | None, prompt_for, tag: str, message_for=None, ns=()):
    """Работа по одному MR (правка) или на чтение (mr=None).
    prompt_for(repo|None) → текст хода (repo — каталог чекаута относительно workspace, None — без MR).
    message_for(done) → сообщение коммита. → (done, skipped, sha, pushed, sid, failed)."""
    with ExitStack() as stack:
        wt = None
        if mr is not None:
            stack.enter_context(repo_lock(lockdir(ctx), mr["project"]))
            git = ctx.services.git
            wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
            if wt is None:
                return {}, {n: "нет чекаута ветки MR" for n in ns}, "", False, sid, False
        data, sid = turn(ctx, eng, prompt_for(repo_dir(ctx, wt.path) if wt is not None else None), sid,
                         DEV if wt is not None else READER, tag)
        if data is None:
            if wt is not None and ctx.services.git.dirty(wt.path):
                discard(wt.path, "HEAD")
            return {}, {}, "", False, sid, True  # ход сорвался — не помечаем, следующий прогон повторит
        done, skipped = parse_report(data)
        pushed, sha = False, ""
        if wt is not None:
            msg = message_for(done) if message_for else "fix: address review comments"
            pushed, sha = land(ctx, mr, wt, bool(done), msg)
        return done, skipped, sha, pushed, sid, False
