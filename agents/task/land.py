"""Посадка правки задачи в одной репе (land_repo): пины пакетов задачи → lock → стиль → сборка → гейт AW → один ход
починки → коммит, push, MR (+ MR adcu со сдвигом сабмодуля) | патч (dry / красная). Статусы — в итог по шагам."""

from __future__ import annotations
import os
import re
import time
from orchestrator.core.services import units
from orchestrator.core.services.vcs.repo import dry_patch, land_check, save_patch, stage_all
from orchestrator.agents.shared import land
from orchestrator.agents.shared.verify import ensure_verify
from orchestrator.agents.shared.session import session_key, tracedir
from orchestrator.core.services.vcs.repo import git_out as _git
from orchestrator.core.services.vcs.repo import git as run_git
from orchestrator.agents.task.checkout import discard_worktree, repo_style
from orchestrator.agents.task.render import mr_body
from orchestrator.agents.task.sub_bump import sub_bump_mr

# Сбой инфраструктуры, не модели: lock/экспорт пакетов, песочница хода (ADAS-54976: две из трёх попыток ступени 2
# ушли на lock — гейт формулы чуть не написал «не выходит» про кодера, который был ни при чём)
INFRA = re.compile(
    r"lock не перегенерировался|Lockfile check failed|not in lockfile|песочниц|conan export|"
    r"сборка не прошла \(инфраструктура\)",
    re.I,
)


def infra(ctx, key: str, why: str) -> None:
    """Сбой инфраструктуры по задаче → units.infra (гейт формулы не засчитывает попытку) и мне с причиной."""
    units.put(ctx.ledger, key, "infra", {"why": why[:400], "at": time.time()}, dry=ctx.dry_run)
    ctx.report(key, f"❗ к тебе: {key} — инфраструктура, не модель: {why[:300]}", once=f"infra:{key}:{why[:80]}")


# пункты гейта формулы AW, которые видны по самой правке — проверяются до push (дешевле нового задания после)
GATE_LOCAL = ("contract_bus", "criterion", "aw_param", "drift", "test_split")


STAGE_GATE = {"contract": ("contract", "contract_bus")}  # ступень → пункты гейта до push (нет ступени — все)


def aw_gate_local(ctx, key: str, repo: str, wt: str) -> str:
    """AW-задача: гейт формулы по локальной правке (снимок рабочего дерева коммитом без HEAD) → красное или ''."""
    from orchestrator.core.services.aw import migration as aw_migration

    card = units.get(ctx.ledger, key, "aw") or {}
    if repo != aw_migration.PROJECT or not card.get("node"):
        return ""
    try:
        stage_all(wt)
        tree = run_git(wt, "write-tree").stdout.strip()
        snap = run_git(wt, "commit-tree", tree, "-p", "HEAD", "-m", "aw gate snapshot").stdout.strip()
        run_git(wt, "reset", "-q")
        src = aw_migration.Src(wt, snap)
        pas = aw_migration.passport(src, card["node"]) if snap else None
        items = aw_migration.formula_gate(src, pas, card) if pas else []
    except Exception as e:  # noqa: BLE001 — гейт до push вспомогательный: после push его повторит open_items
        ctx.log.info(f"task {key}: гейт до push не посчитан ({type(e).__name__}: {e})")
        return ""
    # ступень задачи: на «contract» (ступень 1 — только тест паритета) пункты переезда (criterion, aw_param…) красные по
    # определению; 21.11 ADAS-55323 гейт их требовал, fix_gate «доделай сейчас» сделал ступень 2 — и сломал сборку
    allowed = STAGE_GATE.get(card.get("stage", ""), GATE_LOCAL)
    return "; ".join(f"{i['id']}: {i['detail'][:200]}" for i in items if not i["ok"] and i["id"] in allowed)


def land_repo(
    ctx, key, plan, repo, wt, branch, mr_ref, results, addressed, skipped, base=None, fix=None, fix_gate=None
):
    """Правка одной репы → стиль → сборка → коммит+push+MR (live) | патч (dry). Пишет статусы в results."""
    mine = [n for n, r in enumerate(results, 1) if r["repo"] == repo]
    done = [n for n in mine if n in addressed]

    def mark(status, ns=mine, **extra):
        for n in ns:
            results[n - 1].update(status=status, **extra)

    _mark_unaddressed(ctx, key, repo, mine, results, addressed, skipped)
    if not done:
        discard_worktree(wt)
        return
    for n in done:
        results[n - 1]["summary"] = addressed[n]
    if not _git(wt, "status", "--porcelain").strip():
        mark("кодер отчитался, но файлы не изменены", done)
        return
    red = _red_patch(ctx, key, repo, wt)
    if not ctx.dry_run and _pins_wait(ctx, key, repo, wt, results, done, red, mark):
        return
    ensure_verify(ctx, repo, wt)  # нет verify — собрать из .gitlab-ci.yml (не вышло — land_check откажет)
    why = land_check(ctx.settings, repo, wt, ctx.log)  # lock-файлы → стиль → сборка
    if why.startswith("кодер правил lock"):
        mark(why, done)
        return
    if ctx.dry_run:
        dest = os.path.join(tracedir(ctx), f"oc-taskdiff-{ctx.run_id}-{repo.rsplit('/', 1)[-1]}.patch")
        dry_patch(wt, dest)
        ctx.log.info(f"[dry] {repo}: правка → {dest}; сборка {'КРАСНАЯ' if why else 'зелёная'}")
        mark("dry: сборка красная" if why else "dry: сборка зелёная", done)
        return
    if not why and fix_gate is not None:
        why = _gate_turn(ctx, key, repo, wt, fix_gate)
    why = land.repair_once(
        ctx,
        why,
        (lambda w: fix(repo, wt, w)) if fix else None,
        lambda: land_check(ctx.settings, repo, wt, ctx.log),
        f"task {key} / {repo}",
    )
    if why:
        _red_out(ctx, key, repo, wt, why, red, done, mark)
        return
    _push(ctx, key, plan, repo, wt, branch, mr_ref, results, mine, done, base, red, mark)


def _mark_unaddressed(ctx, key, repo, mine, results, addressed, skipped):
    """Статусы пунктов репы, которые кодер пропустил или по которым не отчитался."""
    for n in mine:
        if n in skipped:
            results[n - 1]["status"] = f"пропущен: {skipped[n]}"
            if INFRA.search(str(skipped[n])):
                infra(ctx, key, f"{repo}: пропущен пункт — {skipped[n]}")
        elif n not in addressed:
            results[n - 1]["status"] = "кодер не отчитался"


def _red_patch(ctx, key, repo, wt) -> str:
    """Патч правки — до land_check: он сам откатывает чекаут на красном lock (ADAS-54976: патч правки пустой,
    работа пропала). → путь | '' (не снялся)."""
    red = os.path.join(tracedir(ctx), f"oc-taskred-{key}-{ctx.run_id}-{repo.rsplit('/', 1)[-1]}.patch")
    try:
        save_patch(wt, red)
    except Exception:  # noqa: BLE001 — патч вспомогательный
        return ""
    return red


def _pins_wait(ctx, key, repo, wt, results, done, red, mark) -> bool:
    """Пакет из соседнего шага задачи: stable ещё не выпущен — пин на сборку его MR; нет сборки — ждём её
    (пункт open_items, чекаут откатан) → True."""
    from orchestrator.agents.ci import dep_pin
    from orchestrator.agents import open_items

    # пакет этой задачи запушен в ЭТОМ прогоне — любая найденная сборка его MR старая: ждём новую
    fresh = {r["repo"] for r in results if r.get("repo") != repo and str(r.get("status", "")).startswith("запушено")}
    try:
        repinned, waiting = dep_pin.repin(ctx, key, wt, fresh=fresh)
    except Exception as e:  # noqa: BLE001 — 502/таймаут GitLab: правка цела, сборка решит как раньше (ревью 26.11)
        ctx.log.warn(f"task {key} / {repo}: перепин пакетов не проверен ({type(e).__name__}: {e}) — как есть")
        repinned, waiting = [], []
    if waiting:
        for u, src in waiting:
            open_items.add(
                ctx,
                key,
                "build",
                f"{u.name}@{u.project}",
                f"сборка {u.name} в MR задачи ({src or u.project})",
                src="task",
                blocks=True,
            )
        discard_worktree(wt)
        what = "; ".join(
            f"{u.name}/{u.ver}@{u.chan} не выпущен, сборки MR {src or u.project} ещё нет" for u, src in waiting
        )
        mark(f"ждём сборку пакета: {what} — не собираю" + (f"; патч правки: {red}" if red else ""), done)
        return True
    if repinned:
        ctx.log.info(f"task {key} / {repo}: " + "; ".join(repinned))
        for n in done:
            results[n - 1]["summary"] = f"{results[n - 1].get('summary', '')} ({'; '.join(repinned)})".strip()
    return False


def _gate_turn(ctx, key, repo, wt, fix_gate) -> str:
    """Сборка зелёная, гейт формулы AW до push красный → один ход починки в той же сессии и пересборка.
    → причина красной сборки | ''."""
    gate = aw_gate_local(ctx, key, repo, wt)
    if not gate:
        return ""
    ctx.log.info(f"task {key} / {repo}: гейт формулы до push красный — {gate[:300]} — ход починки")
    fix_gate(repo, wt, gate)
    why = land_check(ctx.settings, repo, wt, ctx.log)
    left = "" if why else aw_gate_local(ctx, key, repo, wt)
    if left:
        ctx.log.info(f"task {key} / {repo}: гейт до push всё ещё красный ({left[:200]}) — пушу, рецепт поставит гейт")
    return why


def _red_out(ctx, key, repo, wt, why, red, done, mark):
    """Сборка красная и после починки: правка — в патч, чекаут откатан, статус «не пушу»."""
    fresh = land.drop_red(
        wt,
        red,
        dirty=lambda: bool(_git(wt, "status", "--porcelain").strip()),
        undo=lambda: discard_worktree(wt),
        save=save_patch,
    )
    dest = fresh or red  # свежего (после починки) нет — патч, снятый до сборки
    if INFRA.search(why):
        infra(ctx, key, f"{repo}: {why}")
    why = why if "не пушу" in why else f"{why} — не пушу"
    mark(why + (f"; патч правки: {dest}" if dest else ""), done)


_PUSH_FAIL = {
    "dry": "не запушено",
    "failed": "push не удался",
    "empty": "правка не попала в коммит (только сабмодуль или исключённые пути) — не запушено",
}


def _push(ctx, key, plan, repo, wt, branch, mr_ref, results, mine, done, base, red, mark):
    """Зелёная сборка → коммит+push+MR, затем MR adcu со сдвигом сабмодуля."""
    from orchestrator.core.services.vcs import build_gate

    pre = build_gate.BASE_RED.get(repo) or []  # красные и без правки — MR назовёт их в «Как проверено»
    title = _land_title(key, plan, results, done)
    subject = repo_style(ctx, repo)["commit"].format(key=key, title=title)
    how, mr_ref = land.push_branch_mr(
        ctx,
        repo,
        wt,
        branch,
        subject,
        ref=f"{repo} ({key})",
        mr_ref=mr_ref,
        mr_title=subject,
        mr_body=mr_body(key, results, mine, done, base or {}, notes=plan.get("mr_notes", ""), base_red=pre),
        seen=session_key(ticket=key),
        target=(base or {}).get("branch", ""),
    )
    # 27.11 (ревью): патч живёт до успешного push — push отклонён / acting не дал: следующий прогон кладёт правку из
    # патча, а не делает её заново (коммит был только в клоне, ensure_repo его сбрасывает)
    if how in _PUSH_FAIL:
        mark(_PUSH_FAIL[how] + (f"; патч правки: {red}" if red and os.path.exists(red) else ""), done)
        return
    if red and os.path.exists(red):
        os.remove(red)  # запушено — патч не нужен
    status = "запушено" if mr_ref else "запушено, MR не создан (GitLab) — создам следующим прогоном"
    try:
        adcu_mr = sub_bump_mr(ctx, repo, branch, _git(wt, "rev-parse", "HEAD").strip(), key, title, mr_ref)
    except Exception as e:  # noqa: BLE001 — правка сабмодуля запушена; MR adcu — следующим push
        ctx.log.warn(f"task {key} / {repo}: MR adcu со сдвигом сабмодуля не открыт ({type(e).__name__}: {e})"[:300])
        adcu_mr = ""
    if adcu_mr:
        status += f"; MR adcu со сдвигом сабмодуля: {adcu_mr}"
    mark(status, done, mr=mr_ref)


def _land_title(key, plan, results, done) -> str:
    """Заголовок коммита/MR: один пункт — его заголовок, несколько — суть плана; без повторного «KEY: »."""
    first = results[done[0] - 1]
    title = (first["title"] or first["action"][:60]) if len(done) == 1 else plan.get("summary") or key
    # ключ — один раз: модель часто сама начинает заголовок с «ADAS-N: »
    return re.sub(rf"^\s*(?:{re.escape(key)}\s*[:\-—]\s*)+", "", title).strip() or title
