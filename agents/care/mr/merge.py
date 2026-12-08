"""Ребейз и слияние target в ветку MR: серверный rebase, механика lock-файлов, merge с разрешением
конфликтов моделью и build-gate, ремонт после слияния (вынесено из fix_pipeline, план: архитектура d)."""

from __future__ import annotations

from orchestrator import paths
import os

from orchestrator.services.vcs.repo import build_ok, lock_update, precommit_fix
from orchestrator.services.gitlab_api.live import trace_errors
from orchestrator.services.vcs.repo import build_configured, discard, last_build_log, touched_locks
from orchestrator.services.vcs.checkout import sync_submodules
from orchestrator.agents import prompts, work
from orchestrator.agents.taskctx import (
    lockdir,
    coder_turn,
    open_task_session,
    parent_ticket,
    repo_dir,
    session_key,
    resumed,
)


def _rebase(ctx, mr) -> tuple[bool, str]:
    """→ (сделан, что). Без конфликтов — GitLab API; конфликт — локально с lockfile-слиянием и
    push --force-with-lease на fetched-sha (чужой пуш не затираем). dry — локально и откат."""
    gl, git = ctx.services.gitlab, ctx.services.git
    target = mr.get("target") or gl.default_branch(mr["project"])
    if not mr.get("has_conflicts"):
        if ctx.dry_run:
            ctx.acting("rebase (GitLab API)", mr["id"])
            return True, f"серверный rebase на {target}"
        err = ctx.effect(
            "rebase (GitLab API)",
            mr["id"],
            lambda: gl.rebase(mr["id"]) or "",
            audit="fix_pipeline.server_rebase",
            detail=lambda e: e[:200] if e else "ok",
        )
        if not err:
            return True, f"серверный rebase на {target}"
        # merge без конфликта, а ребейз по коммитам — с конфликтом: дальше локально (как при has_conflicts)
        ctx.log.info(f"{mr['id']}: серверный rebase не прошёл ({err[:120]}) — локально")
    wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
    if not wt:
        return False, "нет чекаута для локального rebase"
    tsha = git.fetch_ref(wt, target)
    if not tsha:
        return False, f"не зафетчился {target}"
    ok, note = git.rebase_onto(wt, tsha)
    if ok and note.startswith("0 коммит"):  # после ребейза ветка = target: изменений MR не осталось
        discard(wt.path, wt.remote_sha)
        return False, "после rebase в ветке не осталось коммитов — не пушу"
    if not ok:
        # и код, и несливающийся построчно lockfile — в merge: там lockfile берётся стороной MR и
        # перегенерируется lock-update, код разрешает модель
        if note.startswith(("конфликт не в lockfile", "lockfile не сливается")) and ctx.settings.get(
            "fix_pipeline.resolve_conflicts", True
        ):
            return _merge_resolve(ctx, mr, wt, target, tsha, note)
        return False, note
    ctx.log.info(f"{mr['id']}: локальный rebase — {note}")
    res = work.push(ctx, mr, wt, "push rebased branch")
    if res is None:
        discard(wt.path, wt.remote_sha)
        return True, f"локальный rebase (dry): {note}"
    if not res:
        return False, "push с lease отклонён (ветку двигали?)"
    return True, f"локальный rebase: {note}"


_TRIED = "слияние этой пары head уже пробовали"


def _merge_resolve(ctx, mr, wt, target, tsha, rebase_note) -> tuple[bool, str]:
    """Конфликт в коде: rebase не годится (по ходу на каждый коммит, переписывает чужую историю) —
    вливаем target в ветку (`merge`, обычный push), конфликты разрешает модель одним ходом в
    сессии задачи (автор MR), затем обязательный build-gate. Не пушим — итог слияния остаётся
    в локальной ветке orc/merge-<iid> (посмотреть: git show --remerge-diff)."""
    # Попытка на пару (head MR, head target) — одна за cooldown: проваленное слияние (к человеку)
    # демон не повторяет каждый цикл (ход модели + сборка — десятки минут).
    tag = f"{mr['id']}@{mr.get('sha', '')[:12]}+{tsha[:12]}"
    if not ctx.dry_run:
        age = ctx.ledger.age("fp_merge", tag)
        if age is not None and age < ctx.settings.get("fix_pipeline.retry_after", 4 * 3600):
            return False, f"{_TRIED} {int(age // 60)} мин назад"
    # метка — ПОСЛЕ попытки (итог или ошибка): оборванная перезапуском демона попытка (сборка убита
    # посреди) не считается — следующий проход повторит, а не «уже пробовали» на 4 ч (adcu !2819)
    try:
        return _merge_attempt(ctx, mr, wt, target, tsha)
    finally:
        if not ctx.dry_run:
            ctx.ledger.mark("fp_merge", tag)


def _merge_attempt(ctx, mr, wt, target, tsha) -> tuple[bool, str]:
    """Сама попытка слияния (см. _merge_resolve): восстановление контекста → разрешение → ремонт — под локом
    сессии задачи (архитектура c)."""
    from orchestrator.core.slots import session_chain

    with session_chain(session_key(mr), lockdir(ctx)):
        return _merge_attempt_locked(ctx, mr, wt, target, tsha)


HUNK_CTX = 15
HUNKS_CAP = 12000


def _hunks(root, files) -> str:
    """Конфликтные куски ±HUNK_CTX строк — на старт хода: модель видит, что разрешать, без чтения файлов."""
    out, total = [], 0
    for f in files:
        try:
            with open(os.path.join(root, f), errors="replace") as fh:
                lines = fh.read().splitlines()
        except OSError:
            continue
        marks = [i for i, ln in enumerate(lines) if ln.startswith(("<<<<<<<", ">>>>>>>"))]
        spans = []
        for a, b in zip(marks[::2], marks[1::2]):
            lo, hi = max(0, a - HUNK_CTX), min(len(lines), b + HUNK_CTX + 1)
            if spans and lo <= spans[-1][1]:
                spans[-1] = (spans[-1][0], hi)
            else:
                spans.append((lo, hi))
        for lo, hi in spans:
            body = "\n".join(f"{i + 1:5} {lines[i]}" for i in range(lo, hi))
            if total + len(body) > HUNKS_CAP:
                return "\n\nКонфликтные места (начало; остальное читай сам):" + "".join(out) if out else ""
            out.append(f"\n--- {f}:{lo + 1}-{hi}\n{body}")
            total += len(body)
    return "\n\nКонфликтные места (±%d строк):" % HUNK_CTX + "".join(out) if out else ""


def _merge_attempt_locked(ctx, mr, wt, target, tsha) -> tuple[bool, str]:
    git = ctx.services.git
    eng = ctx.services.engine
    key = session_key(mr)
    # сессию — ДО merge: ход восстановления контекста должен видеть чистый чекаут
    sid, prefix = open_task_session(ctx, key, parent_ticket(mr), mr, "merge-ctx", eng=eng)
    base = git._git(wt.path, "merge-base", "HEAD", tsha).stdout.strip()
    ok, files, deleted, locks, note = git.merge_start(wt, tsha)
    if not ok:
        return False, note
    regen = bool(locks) and os.path.isfile(
        os.path.join(
            paths.ROOT,
            "config",
            "lock",
            mr["project"].replace("/", "__") + ".sh",
        )
    )
    if locks and not regen:
        files = files + locks  # перегенерировать нечем — разрешает модель
    preview = "orc/merge-" + mr["id"].rsplit("!", 1)[-1]
    pushed = False
    try:
        verdict = "конфликтов в коде нет"
        if files or deleted:
            rd = repo_dir(ctx, wt.path)
            lines = [f"- {rd}/{f}" for f in files]
            lines += [f"- {rd}/{f} — MR его удалил, а в {target} правили" for f in deleted]
            if regen:
                lines += [
                    f"- {rd}/{f} — НЕ трогай: оркестратор перегенерирует его после твоих правок " "(как lock-джоба CI)"
                    for f in locks
                ]
            runbook, sent = prompts.runbooks_once(
                ctx,
                sid,
                [ctx.services.usecase_runbooks.item("fix_pipeline"), ctx.services.runbooks.item(mr["project"])],
            )
            msg = prompts.render(
                "fix_pipeline.merge",
                tools=prompts.tools_note(resumed(eng, sid)),
                context=prefix,
                runbook=runbook,
                mr=mr["id"],
                target=target,
                base=base[:12],
                tsha=tsha[:12],
                files="\n".join(lines) + _hunks(wt.path, files),
                commits=_target_commits(git, wt, base, tsha),
                mr_files=_mr_files(git, wt, base, rd),
                repo_dir=rd,
            )
            final, sid = coder_turn(ctx, msg, key=key, sid=sid, repo_path=wt.path, tag="merge", eng=eng)
            prefix = ""  # контекст сессии уже восстановлен этим ходом
            prompts.mark_sent(ctx, sid, sent)
            if sid:
                ctx.ledger.audit("fix_pipeline.merge", mr["id"], "session", sid, run_id=ctx.run_id)
            tail = [ln.strip() for ln in (final or "").strip().splitlines() if ln.strip()]
            verdict = tail[-1] if tail else "(пустой ответ)"
            left = git.conflict_markers(wt, files)
            work.merge_commit(ctx, wt, f"Merge branch '{target}' into {mr.get('branch', '')}", remove=deleted)
            git._git(wt.path, "branch", "-f", preview, "HEAD")
            if left:
                return False, f"маркеры конфликта остались: {', '.join(left)}; итог — {preview}"
            if verdict.lower().startswith("human"):
                return False, f"модель: {verdict[:300]}; итог — {preview}"
        else:
            work.merge_commit(ctx, wt, f"Merge branch '{target}' into {mr.get('branch', '')}")
            git._git(wt.path, "branch", "-f", preview, "HEAD")
        if regen:
            if not lock_update(mr["project"], wt.path, ctx.log):
                return False, f"lockfile не перегенерировался; итог — {preview}"
            work.commit(ctx, wt, "Update conan lockfile")
            git._git(wt.path, "branch", "-f", preview, "HEAD")
        ctx.log.info(f"{mr['id']}: слияние {target} — {verdict[:200]}")
        # gitlink подмодуля, сдвинутый target без конфликта, git merge меняет только в индексе — дерево подмодуля
        # оставалось на старом коммите, сборка шла не с тем (бэклог 29.11, ADAS-55324)
        sync_submodules(wt.path, ctx.services.gitlab, ctx.log)
        if not build_configured(ctx.settings, mr["project"], wt.path):  # не «красная»: проверить нечем
            return False, f"нет verify для {mr['project']} (config/verify) — не пушу; итог — {preview}"
        if not _build_ok(ctx, mr["project"], wt.path):
            # смысловой конфликт: текст слился, но target поменял контракт, а код MR о нём не знает
            # (navigation!254: dev перевёл DaDebug на POD, AW-нода MR слала сырую структуру) — один ход
            # кодера с ошибками сборки и коммитами target, затем verify ещё раз
            fixed, why, sid = _merge_repair(ctx, mr, wt, target, base, tsha, key, sid, prefix, eng)
            git._git(wt.path, "branch", "-f", preview, "HEAD")
            if not fixed:
                return False, f"сборка/тесты после слияния красные ({why}); итог — {preview}"
            verdict = f"{verdict[:120]}; после слияния починил: {why}"
        res = work.push(ctx, mr, wt, "push merged branch")
        if res is None:
            return True, f"merge {target} (dry): {verdict[:200]}; итог — {preview}"
        if not res:
            return False, "push с lease отклонён (ветку двигали?)"
        pushed = True
        return True, f"merge {target}: {verdict[:200]}"
    finally:
        git.merge_abort(wt)
        if not pushed:  # чекаут — как в origin; итог (если был) — в preview-ветке
            discard(wt.path, wt.remote_sha)


def _build_ok(ctx, project: str, path: str) -> bool:
    """Сборка ветки после слияния. lock_by_ci (adcu): lock в ветке пишет CI-джоба conan-lock-update, после подъёма
    пинов он отстаёт до её прогона — строгий install падал «not in lockfile» (08.12 adcu!3047). Перегенерация — только
    для локальной сборки (как build_gate.land_check), в коммит не идёт."""
    from orchestrator.services.vcs.build_gate import lock_by_ci
    from orchestrator.services.vcs.repo import git as run_git

    local = project in lock_by_ci(ctx.settings)
    if local and lock_update(project, path, ctx.log) is False:
        return False
    try:
        return build_ok(ctx.settings, project, path, ctx.log, require=True)
    finally:
        for f in touched_locks(path) if local else []:
            run_git(path, "checkout", "HEAD", "--", f)


def _target_commits(git, wt, base: str, tsha: str, limit: int = 30) -> str:
    """Коммиты target с развилки одной строкой — по названиям видно, где target поменял контракт."""
    out = git._git(wt.path, "log", "--oneline", "--no-merges", "-n", str(limit), f"{base}..{tsha}").stdout.strip()
    return out or "(нет)"


def _mr_files(git, wt, base: str, rd: str, limit: int = 100) -> str:
    """Весь след MR (файлы, которые MR меняет относительно развилки), не только конфликтные: параллельный
    путь MR (navigation!254: nodes/assistant_aw_node.cpp) без конфликта иначе не попадает в поле зрения."""
    names = [n for n in git._git(wt.path, "diff", "--name-only", base, "HEAD").stdout.split() if n]
    lines = [f"- {rd}/{n}" for n in names[:limit]]
    if len(names) > limit:
        lines.append(f"- … и ещё {len(names) - limit}")
    return "\n".join(lines) or "(нет)"


def _merge_repair(ctx, mr, wt, target, base, tsha, key, sid, prefix, eng) -> tuple[bool, str, str]:
    """Verify после слияния красный → один ход кодера: ошибки сборки + коммиты target с развилки, правка
    мест MR под новый контракт target; коммит, verify ещё раз. → (зелёная, что сделано/почему нет, sid)."""
    git = ctx.services.git
    raw = last_build_log(mr["project"])
    errors = trace_errors(raw) if raw else "(лога сборки нет)"
    commits = _target_commits(git, wt, base, tsha)
    msg = prompts.render(
        "fix_pipeline.merge_fix",
        tools=prompts.tools_note(resumed(eng, sid)),
        mr=mr["id"],
        target=target,
        errors=errors[:6000],
        commits=commits,
        base=base[:12],
        tsha=tsha[:12],
        repo_dir=repo_dir(ctx, wt.path),
    )
    final, sid = coder_turn(ctx, (prefix or "") + msg, key=key, sid=sid, repo_path=wt.path, tag="merge-fix", eng=eng)
    cause = next(
        (
            ln.split(":", 1)[1].strip()
            for ln in reversed((final or "").splitlines())
            if ln.strip().lower().startswith("cause:")
        ),
        "",
    )
    if touched_locks(wt.path):
        return False, "кодер правил lock-файл", sid
    files = work.commit(ctx, wt, f"fix: после слияния {target} — {cause or 'контракт из ' + target}")
    if not files:
        return False, "кодер не дал правок", sid
    precommit_fix(wt.path, files, ctx.log, amend=True)
    if not _build_ok(ctx, mr["project"], wt.path):
        return False, "правка кодера не помогла", sid
    ctx.log.info(f"{mr['id']}: после слияния {target} — починил ({len(files)} файл(ов)): {cause[:160]}")
    return True, cause or f"{len(files)} файл(ов)", sid
