"""Задача: правка и посадка — чекауты всех реп, один ход правки на все шаги (implement), по репе: стиль →
сборка → push+MR (_land), гейт AW, пересечение с чужими правками."""

from __future__ import annotations
import os
import re
import time
from contextlib import ExitStack
from orchestrator.services import units
from orchestrator.services.vcs.repo import (
    discard,
    dry_patch,
    land_check,
    last_build_log,
    last_build_log_path,
    save_patch,
    stage_all,
)
from orchestrator.services.vcs.repo import ensure_repo, fresh_worktree, repo_lock
from orchestrator.agents import prompts, work
from orchestrator.agents.taskctx import DEV, lockdir, repo_dir, resumed, session_key, tracedir
from orchestrator.services.vcs.repo import git_out as _git
from orchestrator.services.vcs.repo import red_excerpt  # noqa: F401 — разбор лога сборки (общий с MCP)
from orchestrator.agents.task.render import step_labels, mr_body
from orchestrator.agents.task.plan import _turn  # noqa: F401
from orchestrator.services.vcs.repo import git as run_git


def stack_base(ctx, repo: str, steps: list[dict]) -> dict:
    """База цепочки для репы: шаг плана с base="group/proj!N" — мой открытый MR той же репы → {id, branch, web_url};
    иначе {} (ветка от дефолтной, как раньше). Задачи одной цепочки (ADAS-54815…18) — веткой поверх ветки."""
    ref = next((st.get("base") for st in steps if st.get("repo") == repo and st.get("base")), "")
    if not ref:
        return {}
    gl = ctx.services.gitlab
    try:
        m = gl.get_mr(ref)
    except Exception:  # noqa: BLE001
        m = None
    if not m or m.get("project") != repo or not m.get("mine", True) or m.get("state", "opened") != "opened":
        ctx.log.info(f"{repo}: база {ref} не годится (не открыт / не мой / другая репа) — ветка от дефолтной")
        return {}
    return {"id": m["id"], "branch": m.get("branch", ""), "web_url": m.get("web_url", "")}


def repo_style(ctx, repo: str) -> dict:
    """Формат коммита/MR и ветки по правилам репы (settings repo_style.<репа>: commit, branch) — appware требует
    `[ADAS-N]: …` и ветку `ADAS-N/topic` (docs/code-style.md), демон писал всем `ADAS-N: …` и `orc/ADAS-N`."""
    style = (ctx.settings.get("repo_style", {}) or {}).get(repo) or {}
    return {"commit": style.get("commit") or "{key}: {title}", "branch": style.get("branch") or "orc/{key}"}


def _slug(text: str, n: int = 32) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:n].rstrip("-")


def _checkout(ctx, key: str, repo: str, base_branch: str = "", new_mr: str = "", topic: str = ""):
    """Ветка шага: MR задачи в репе → его ветка; иначе новая orc/<тикет> от base_branch (цепочка поверх открытого
    MR) или от дефолтной. new_mr (заголовок) — просят отдельный MR: новая ветка (от base_branch, если план строит
    поверх MR, иначе от дефолтной), открытый MR задачи не трогаем. MR задачи на ручной паузе — не правим: → (None, "", "hold:<id>"). → (wt, branch, mr_ref).
    """
    from orchestrator.agents.inbox import hold as holds

    gl = ctx.services.gitlab
    # только МОЙ открытый MR задачи: MR коллеги с тем же ключом — не наша ветка, правка туда не идёт
    # (docs/safety.md; ревью кода, H5) — тогда своя ветка orc/<тикет>
    existing = [
        m for m in (gl.mrs_for_ticket(key, repo)) if m.get("mine", True) and m.get("state", "opened") == "opened"
    ]
    main_branch = repo_style(ctx, repo)["branch"].format(
        key=re.sub(r"[^A-Za-z0-9._-]+", "-", key).strip("-"), topic=_slug(topic) or "change"
    )
    tail = ("-" + re.sub(r"[^a-z0-9]+", "-", new_mr.lower()).strip("-")[:24]) if new_mr else ""
    branch = (main_branch + tail)[:64].rstrip("-")

    def iid(m):
        n = str(m.get("id", "")).rsplit("!", 1)[-1]
        return int(n) if n.isdigit() else 0

    # 27.11 (ревью): отдельный MR (ветка orc/<KEY>-<хвост>) — не MR задачи: GitLab отдаёт новые первыми, и правки
    # задачи уходили в отдельный MR; повторный new_mr — в свой же MR, а не новой веткой от базы (push отклонялся)
    mine = (
        [m for m in existing if m.get("branch") == branch]
        if new_mr
        else (
            sorted(
                [m for m in existing if not str(m.get("branch", "")).startswith(main_branch + "-")] or existing, key=iid
            )
        )
    )
    if mine:
        # 23.11 appware!376: «отдельный MR» ушёл коммитом в открытый MR задачи, стоявший на ручной паузе
        if holds.get(ctx, mine[0]["id"]):
            return None, "", f"hold:{mine[0]['id']}"
        branch = mine[0]["branch"]
        return ensure_repo(ctx.settings, gl, repo, branch, ctx.log), branch, mine[0]["id"]
    # 27.11 ADAS-55590: шаг rc с base rc!1 и new_mr ушёл веткой от пустого master — base плана (stack_base: мой
    # открытый MR той же репы) не сбрасываем; в открытый MR задачи new_mr не коммитит и так (existing выше)
    # аудит 28.11: ветка orc/<KEY> уже есть на GitLab, а открытого MR нет — новая ветка от базы с тем же именем
    # отвергалась push'ем каждый прогон. Ветка без единого MR (push прошёл, create_mr упал) — продолжаем её, MR создаст
    # push_branch_mr; у ветки был MR (влит/закрыт) — её коммиты не наши: новое имя с суффиксом
    if gl.branch_sha(repo, branch):
        history = gl.mrs_of_branch(repo, branch)
        if history == []:
            return ensure_repo(ctx.settings, gl, repo, branch, ctx.log), branch, ""
        base_name = branch
        for n in range(2, 10):
            branch = f"{base_name[:60]}-{n}"
            if not gl.branch_sha(repo, branch):
                break
    wt = fresh_worktree(ctx.settings, gl, repo, base_branch or gl.default_branch(repo), branch, ctx.log)
    return wt, branch, ""


def _discard(wt):
    discard(wt, "HEAD")


def _pick(data: dict, key: str, field: str) -> dict[int, str]:
    out = {}
    for it in data.get(key) or []:
        try:
            out[int(str(it.get("n", "")).lstrip("#"))] = str(it.get(field, "") or "").strip()
        except (ValueError, AttributeError):
            continue
    return out


def _apply_saved(steps: list[dict], co: dict) -> dict[str, str]:
    """Продолжение: сохранённый патч правки прошлого прогона (шаги репы с одним патчем) — на чистый чекаут, без модели.
    → {репа: патч} для легших; не лёг — чекаут как был, шаг уйдёт модели с подсказкой."""
    applied = {}
    for repo in {st["repo"] for st in steps}:
        patches = {st.get("patch") for st in steps if st["repo"] == repo}
        wt = co[repo][0]
        if len(patches) != 1 or not next(iter(patches)) or not wt or _git(wt, "status", "--porcelain").strip():
            continue
        patch = next(iter(patches))
        r = run_git(wt, "apply", "--index", patch)
        if r.returncode == 0:
            applied[repo] = patch
        else:
            _discard(wt)
    return applied


def implement(ctx, key: str, plan: dict, sid: str, eng) -> tuple[list[dict], str]:
    """Ход 2 — ОДИН на все шаги (как фикс в gitlab_comments): чекауты всех реп до хода, правка, затем
    по каждой репе отдельно стиль → сборка → push+MR (live) | патч (dry). → (итог по шагам, sid)."""
    steps = plan["steps"]
    repos = sorted({s["repo"] for s in steps})  # сортировка — один порядок локов у всех процессов
    results = [dict(s) for s in steps]
    with ExitStack() as stack:
        for repo in repos:
            stack.enter_context(repo_lock(lockdir(ctx), repo))
        bases = {repo: stack_base(ctx, repo, steps) for repo in repos}
        co = {repo: _repo_checkout(ctx, key, repo, steps, bases[repo]) for repo in repos}
        applied = _apply_saved(steps, co)  # продолжение: правка прошлого прогона — без модели
        lines = _step_lines(ctx, steps, co, applied, results)
        if not lines and not applied:
            return results, sid
        lines += _overlap_lines(ctx, key, steps, bases)
        box = {"sid": sid}
        data = _implement_turn(ctx, key, plan, lines, box, eng) if lines else {}
        # 28.11 (ревью сессий 25–27.11, 7 из 21): правка без build_check — оркестратор больше не тратит отдельный ход
        # модели «ты ни разу не вызвал build_check» (ход-упрёк, после которого модель всё равно собирала). Сборку
        # делает сам _land (land_check → стиль → сборка и тесты); зелёная — модель не зовём, красная — один ход
        # «почини» (fix_red) с упавшими тестами и выдержкой лога, той же сессией.
        addressed, skipped = _pick(data, "addressed", "summary"), _pick(data, "skipped", "reason")
        for n, st in enumerate(steps, 1):
            if st["repo"] in applied:
                addressed[n] = st.get("summary") or f"правка прошлого хода из {applied[st['repo']]}"
        for k in ("jira_comment", "mr_notes"):
            if str(data.get(k, "") or "").strip():
                plan[k] = str(data[k]).strip()
        fix_red, fix_gate = _repair_turns(ctx, box, eng)
        # пакеты задачи — первыми (локи выше — в общем порядке): 26.11 ревью — adcu (по алфавиту раньше rc) садился
        # до rc и пинился на старую сборку rc или уходил в «инфраструктуру»
        from orchestrator.services.facts import packages

        pkgs = set(packages().values())
        for repo in sorted(repos, key=lambda r: r not in pkgs):
            wt, branch, mr_ref = co[repo]
            if wt:
                _land(
                    ctx,
                    key,
                    plan,
                    repo,
                    wt,
                    branch,
                    mr_ref,
                    results,
                    addressed,
                    skipped,
                    bases[repo],
                    fix=fix_red,
                    fix_gate=fix_gate,
                )
    return results, box["sid"]


def _repo_checkout(ctx, key: str, repo: str, steps: list[dict], base: dict):
    """Чекаут ветки задачи в репе → (wt, ветка, MR | 'hold:<MR>' | '')."""
    mine = [s for s in steps if s["repo"] == repo]
    return _checkout(
        ctx,
        key,
        repo,
        base.get("branch", ""),
        next((s.get("title") or "new" for s in mine if s.get("new_mr")), ""),
        topic=next((s.get("title") or s.get("action", "") for s in mine), ""),
    )


def _step_lines(ctx, steps: list[dict], co: dict, applied: dict, results: list[dict]) -> list[str]:
    """Шаги для хода правки: «#n (метка) [каталог/, ветка] что сделать | Тест». Нет чекаута / MR на паузе —
    статус в итог, шаг не в ход; правка прошлого прогона уже наложена — не в ход."""
    labels, lines = step_labels(steps), []
    for n, st in enumerate(steps, 1):
        wt, branch, ref = co[st["repo"]]
        if not wt:
            results[n - 1]["status"] = (
                f"MR {ref[5:].rsplit('/', 1)[-1]} на паузе — не правлю (сними паузу или попроси отдельный MR)"
                if ref.startswith("hold:")
                else "нет чекаута"
            )
            continue
        if st["repo"] in applied:
            continue
        hint = f" (правка прошлого хода — в патче {st['patch']}: он не лёг, перенеси её)" if st.get("patch") else ""
        lines.append(
            f"#{n} ({labels.get(st.get('n', n), n)}) [{repo_dir(ctx, wt)}/, ветка {branch}] {st['action']}{hint}"
            f" | Тест: {st['test'] or '(подбери сам)'}"
        )
    return lines


def _overlap_lines(ctx, key: str, steps: list[dict], bases: dict) -> list[str]:
    """Файлы плана уже меняет другой мой невлитый MR — предупреждение в ход правки и строка мне."""
    clash = overlaps(ctx, key, steps, bases)
    if not clash:
        return []
    ctx.report(
        key,
        "пересечение плана с моими открытыми MR: " + "; ".join(c.lstrip("- ") for c in clash),
        once=f"task-overlap:{key}:{'|'.join(clash)}",
    )
    return [
        "",
        "ПЕРЕСЕЧЕНИЕ С МОИМИ ОТКРЫТЫМИ MR (эти файлы уже меняет другой невлитый MR — не делай его работу "
        "заново и не перетирай: нужное там уже есть — используй/дополни по нему; спорное — в skipped с "
        "причиной «пересекается с !N»):",
        *clash,
    ]


def _implement_turn(ctx, key: str, plan: dict, lines: list[str], box: dict, eng) -> dict:
    """Ход правки по всем шагам; box["sid"] ← сессия хода. → отчёт модели."""
    # 22.11 (ревью сессий): ход правки заново исследовал то, что план уже нашёл (история могла уйти в ротацию/
    # сжатие) — опорные факты плана (файлы, строки) — прямо в задание
    context = (
        prompts.block(
            "ОПОРНЫЕ ФАКТЫ ПЛАНА (файлы и строки уже найдены — целиком не перечитывай):\n"
            + str(plan.get("context") or "")[:6000]
        )
        if plan.get("context")
        else ""
    )
    data, box["sid"] = _turn(
        ctx,
        prompts.render(
            "task.implement",
            tools=prompts.tools_note(resumed(eng, box["sid"])),
            key=key,
            steps="\n".join(lines),
            context=context,
        ),
        sid=box["sid"],
        agent=DEV,
        tag="implement",
        eng=eng,
    )
    return data


def _repair_turns(ctx, box: dict, eng):
    """→ (fix_red, fix_gate) для _land: один ход той же сессии (box["sid"]) на красную сборку / красный гейт AW."""

    def fix_red(repo, wt, why):
        """Красная сборка → ход «почини»: упавшие тесты и вывод из лога."""
        msg = prompts.render(
            "task.fix_red",
            repo=repo_dir(ctx, wt),
            repo_abs=wt,
            why=why,
            log=red_excerpt(last_build_log(repo)),
            log_path=last_build_log_path(repo) or "(нет)",
        )
        _, box["sid"] = _turn(ctx, msg, sid=box["sid"], agent=DEV, tag="fixred", eng=eng)

    def fix_gate(repo, wt, why):
        """Гейт формулы AW до push красный → ход «доделай» (config/prompts/aw.md fix_gate)."""
        msg = prompts.render("aw.fix_gate", repo=repo_dir(ctx, wt), why=why)
        _, box["sid"] = _turn(ctx, msg, sid=box["sid"], agent=DEV, tag="fixgate", eng=eng)

    return fix_red, fix_gate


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
    from orchestrator.services.aw import migration as aw_migration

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


def _land(ctx, key, plan, repo, wt, branch, mr_ref, results, addressed, skipped, base=None, fix=None, fix_gate=None):
    """Правка одной репы → стиль → сборка → коммит+push+MR (live) | патч (dry). Пишет статусы в results."""
    mine = [n for n, r in enumerate(results, 1) if r["repo"] == repo]
    done = [n for n in mine if n in addressed]

    def mark(status, ns=mine, **extra):
        for n in ns:
            results[n - 1].update(status=status, **extra)

    _mark_unaddressed(ctx, key, repo, mine, results, addressed, skipped)
    if not done:
        _discard(wt)
        return
    for n in done:
        results[n - 1]["summary"] = addressed[n]
    if not _git(wt, "status", "--porcelain").strip():
        mark("кодер отчитался, но файлы не изменены", done)
        return
    red = _red_patch(ctx, key, repo, wt)
    if not ctx.dry_run and _pins_wait(ctx, key, repo, wt, results, done, red, mark):
        return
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
    why = work.repair_once(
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
    from orchestrator.agents.care.mr import dep_pin
    from orchestrator.agents.care.tickets import open_items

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
        _discard(wt)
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
    fresh = work.drop_red(
        wt,
        red,
        dirty=lambda: bool(_git(wt, "status", "--porcelain").strip()),
        undo=lambda: _discard(wt),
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
    from orchestrator.services.vcs import build_gate

    pre = build_gate.BASE_RED.get(repo) or []  # красные и без правки — MR назовёт их в «Как проверено»
    title = _land_title(key, plan, results, done)
    subject = repo_style(ctx, repo)["commit"].format(key=key, title=title)
    how, mr_ref = work.push_branch_mr(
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


_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z]{1,5})\b")


def overlaps(ctx, key: str, steps: list[dict], bases: dict | None = None) -> list[str]:
    """Файлы из шагов плана, которые уже меняет мой открытый MR той же репы (кроме MR этой задачи и базы, поверх
    которой задача и так строится) — кодом, не надеясь на модель: ADAS-52713 и LMB !150 оба переписывали
    ToPodHostLane в cpp/node/src/convert.cpp, хотя !150 был в блоке «ОТКРЫТЫЕ MR» промпта плана."""
    gl = ctx.services.gitlab
    try:
        mrs = gl.open_mrs()
    except Exception:  # noqa: BLE001 — без списка правка идёт как раньше
        return []
    out = []
    for repo in sorted({s.get("repo") for s in steps if s.get("repo")}):
        text = " ".join(
            f"{s.get('action', '')} {' '.join(map(str, s.get('items') or []))}" for s in steps if s.get("repo") == repo
        )
        want = {m.group(1).lstrip("./") for m in _PATH.finditer(text)}
        if not want:
            continue
        base = ((bases or {}).get(repo) or {}).get("id", "")
        for m in mrs or []:
            mid = str(m.get("id", ""))
            if (
                not mid.startswith(f"{repo}!")
                or mid == base
                or not m.get("mine", True)
                or key in f"{m.get('title', '')} {m.get('branch', '')}"
            ):
                continue
            try:
                files = set(gl.changed_files(mid))
            except Exception:  # noqa: BLE001
                files = set()
            both = sorted(f for f in files if f in want or any(f.endswith("/" + w) for w in want))
            if both:
                out.append(f"- {mid} «{str(m.get('title', ''))[:80]}»: {', '.join(both[:6])}")
    return out


def sub_bump_mr(ctx, repo: str, branch: str, sha: str, key: str, title: str, sub_mr: str = "") -> str:
    """Правка в сабмодуле adcu (atom_addon) — MR в adcu со сдвигом ссылки на запушенный коммит: ветка того же имени
    (есть — коммит поверх, иначе от master), заголовок с ключом — накат собирает обе правки одной работой
    (care/ride/ride_works). 03.12 ADAS-55840: «сделай правки в аддоне, создай мр в адцу» — MR adcu отложен «до
    мержа аддона», в накат проверять было нечего. → id MR adcu или ''."""
    import tempfile
    from urllib.parse import quote

    from orchestrator.agents.care.ride.ride_pin import PROJECT, sub_paths
    from orchestrator.services.vcs.repo import git_authurl, git_net

    path = sub_paths(ctx).get(repo, "") if sha else ""
    if not path:
        return ""
    gl = ctx.services.gitlab
    remote = git_authurl(gl, PROJECT) or "origin"
    with repo_lock(lockdir(ctx), PROJECT):  # ensure_repo переключает общий чекаут — только под локом
        base = ensure_repo(ctx.settings, gl, PROJECT, "master", ctx.log)
        if not base:
            ctx.log.warn(f"{key}: MR adcu для {path} не открыт — клон adcu не получился")
            return ""
        mine = f"refs/orc-sub/{branch}"
        if (
            git_net(
                ["git", "-C", base, "fetch", "-q", remote, "+refs/heads/master:refs/remotes/origin/master"],
                log=ctx.log,
                what="fetch adcu",
            ).returncode
            != 0
        ):
            ctx.log.warn(f"{key}: MR adcu для {path} не открыт — fetch adcu не прошёл")
            return ""
        has = (
            git_net(
                ["git", "-C", base, "fetch", "-q", remote, f"+refs/heads/{branch}:{mine}"],
                log=ctx.log,
                what="fetch adcu branch",
            ).returncode
            == 0
        )
        with tempfile.TemporaryDirectory(prefix="sub-bump.") as tmp:
            wt = os.path.join(tmp, "wt")
            if run_git(base, "worktree", "add", "-q", "--detach", wt, mine if has else "origin/master").returncode:
                return ""
            try:
                cur = (_git(wt, "ls-tree", "HEAD", "--", path).split() + ["", "", ""])[2]
                if cur != sha:
                    run_git(wt, "update-index", "--cacheinfo", f"160000,{sha},{path}")
                    me = ("-c", "user.name=orchestrator", "-c", "user.email=orchestrator@atom.team")
                    msg = f"{key}: {path} → {sha[:8]} ({repo.rsplit('/', 1)[-1]}: {title})"[:250]
                    if run_git(wt, *me, "commit", "--no-verify", "-qm", msg).returncode:
                        return ""
                    ok = ctx.effect(
                        "push branch",
                        f"{PROJECT} ({key})",
                        lambda: git_net(
                            ["git", "-C", wt, "push", "-q", remote, f"HEAD:refs/heads/{branch}"],
                            log=ctx.log,
                            what=f"push adcu {branch}",
                        ).returncode
                        == 0,
                        audit="git.push",
                        audit_target=PROJECT,
                        detail=lambda ok: f"{branch}: {path} → {sha[:12]}" + ("" if ok else " — push не удался"),
                    )
                    if not ok:
                        return ""
                    work.remember_push(ctx, _git(wt, "rev-parse", "HEAD").strip())
            finally:
                run_git(base, "worktree", "remove", "--force", wt)
    got = (
        gl.cli.json(
            "GET",
            f"/api/v4/projects/{gl._enc(PROJECT)}/merge_requests?state=opened&source_branch={quote(branch, safe='')}",
        )
        or []
    )
    if got:
        return f"{PROJECT}!{got[0]['iid']}"
    body = (
        f"Сдвиг сабмодуля `{path}` на правку {sub_mr or repo} (ветка `{branch}`) — чтобы adcu собрался и поехал в "
        f"накат с ней. Новые push задачи в {repo.rsplit('/', 1)[-1]} двигают ссылку здесь же."
    )
    try:
        return gl.create_mr(PROJECT, branch, "master", f"{key}: {title} ({path})"[:250], body) or ""
    except Exception as e:  # noqa: BLE001 — ветка запушена, MR — следующим push задачи
        ctx.log.warn(f"{key}: ветка adcu {branch} запушена, MR не создан ({type(e).__name__}: {str(e)[:160]})")
        return ""
