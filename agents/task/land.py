"""Задача: правка и посадка — чекауты всех реп, один ход правки на все шаги (implement), по репе: стиль →
сборка → push+MR (_land), гейт AW, пересечение с чужими правками."""
from __future__ import annotations
from orchestrator import paths
import hashlib
import os
import re
import subprocess
import time
from contextlib import ExitStack
from orchestrator.core import Filter, ForEach, Limit, Produce, registry
from orchestrator.services import units
from orchestrator.services.disclosure import role_of
from orchestrator.services.vcs.repo import (
    discard,
    dry_patch,
    land_check,
    last_build_log,
    last_build_log_path,
    save_patch,
    stage_all,
)
from orchestrator.services import identity
from orchestrator.services.vcs.repo import ensure_repo, fresh_worktree, repo_lock
from orchestrator.agents import prompts, work
from orchestrator.agents.taskctx import (
    handoff_note,
    DEV,
    READER,
    engine,
    lockdir,
    repo_dir,
    repo_dir_for,
    resumed,
    save_session,
    session_key,
    task_session,
    tracedir,
    workspace,
)
from orchestrator.services.vcs.repo import git_out as _git
from orchestrator.services.vcs.repo import red_excerpt  # noqa: F401 — разбор лога сборки (общий с MCP)
from orchestrator.agents.bag_facts import BAG as _BAG  # noqa: F401 — бэги задачи (agents/bag_facts)
from orchestrator.agents.bag_facts import compact_passports  # noqa: F401
from orchestrator.agents.bag_facts import passports as _bag_passports
from orchestrator.agents.bag_facts import prefetch as _prefetch_bags
from orchestrator.agents.task_render import (  # noqa: F401 — тексты задачи для людей (agents/task_render)
    step_labels,
    plan_text,
    mr_body,
    _OWN_INFRA,
    _public_status,
    jira_comment,
)
from orchestrator.agents.task.plan import _turn  # noqa: F401


def stack_base(ctx, repo: str, steps: list[dict]) -> dict:
    """База цепочки для репы: шаг плана с base="group/proj!N" — мой открытый MR той же репы → {id, branch, web_url};
    иначе {} (ветка от дефолтной, как раньше). Задачи одной цепочки (ADAS-54815…18) — веткой поверх ветки."""
    ref = next((st.get("base") for st in steps if st.get("repo") == repo and st.get("base")), "")
    if not ref:
        return {}
    gl = ctx.services.gitlab
    try:
        m = gl.get_mr(ref) if hasattr(gl, "get_mr") else None
    except Exception:  # noqa: BLE001
        m = None
    if not m or m.get("project") != repo or not m.get("mine", True) or m.get("state", "opened") != "opened":
        ctx.log.info(f"{repo}: база {ref} не годится (не открыт / не мой / другая репа) — ветка от дефолтной")
        return {}
    return {"id": m["id"], "branch": m.get("branch", ""), "web_url": m.get("web_url", "")}


def _checkout(ctx, key: str, repo: str, base_branch: str = "", new_mr: str = ""):
    """Ветка шага: MR задачи в репе → его ветка; иначе новая orc/<тикет> от base_branch (цепочка поверх открытого
    MR) или от дефолтной. new_mr (заголовок) — просят отдельный MR: новая ветка (от base_branch, если план строит
    поверх MR, иначе от дефолтной), открытый MR задачи не трогаем. MR задачи на ручной паузе — не правим: → (None, "", "hold:<id>"). → (wt, branch, mr_ref)."""
    from orchestrator.agents.inbox import hold as holds

    gl = ctx.services.gitlab
    # только МОЙ открытый MR задачи: MR коллеги с тем же ключом — не наша ветка, правка туда не идёт
    # (docs/safety.md; ревью кода, H5) — тогда своя ветка orc/<тикет>
    existing = [
        m
        for m in (gl.mrs_for_ticket(key, repo) if hasattr(gl, "mrs_for_ticket") else [])
        if m.get("mine", True) and m.get("state", "opened") == "opened"
    ]
    main_branch = "orc/" + re.sub(r"[^A-Za-z0-9._-]+", "-", key).strip("-")
    tail = ("-" + re.sub(r"[^a-z0-9]+", "-", new_mr.lower()).strip("-")[:24]) if new_mr else ""
    branch = (main_branch + tail)[:64].rstrip("-")

    def iid(m):
        n = str(m.get("id", "")).rsplit("!", 1)[-1]
        return int(n) if n.isdigit() else 0

    # 27.11 (ревью): отдельный MR (ветка orc/<KEY>-<хвост>) — не MR задачи: GitLab отдаёт новые первыми, и правки
    # задачи уходили в отдельный MR; повторный new_mr — в свой же MR, а не новой веткой от базы (push отклонялся)
    mine = [m for m in existing if m.get("branch") == branch] if new_mr else (
        sorted([m for m in existing if not str(m.get("branch", "")).startswith(main_branch + "-")] or existing, key=iid)
    )
    if mine:
        # 23.11 appware!376: «отдельный MR» ушёл коммитом в открытый MR задачи, стоявший на ручной паузе
        if holds.get(ctx, mine[0]["id"]):
            return None, "", f"hold:{mine[0]['id']}"
        branch = mine[0]["branch"]
        return ensure_repo(ctx.settings, gl, repo, branch, ctx.log), branch, mine[0]["id"]
    # 27.11 ADAS-55590: шаг rc с base rc!1 и new_mr ушёл веткой от пустого master — base плана (stack_base: мой
    # открытый MR той же репы) не сбрасываем; в открытый MR задачи new_mr не коммитит и так (existing выше)
    wt = fresh_worktree(ctx.settings, gl, repo, base_branch or gl.default_branch(repo), branch, ctx.log)
    return wt, branch, ""


def _discard(wt):
    discard(wt, "HEAD")


def merge_report(first: dict, again: dict) -> dict:
    """Отчёт хода «собери и почини» поверх отчёта правки (27.11 appware!385: он заменял отчёт целиком — в описание MR
    ушли «после первой красной сборки исправлен баг теста» и «описание подготовлено в прошлом ответе»). summary шага —
    из хода правки (что изменено в коде); из починки — шаги, которых там не было, и пропуски; mr_notes и
    jira_comment — из правки, если она их дала."""
    if not (again.get("addressed") or again.get("skipped")):
        return first
    done, gone = _pick(first, "addressed", "summary"), _pick(again, "skipped", "reason")
    done.update({n: s for n, s in _pick(again, "addressed", "summary").items() if not done.get(n)})
    gone.update({n: r for n, r in _pick(first, "skipped", "reason").items() if n not in done})
    out = {**again, **{k: first[k] for k in ("mr_notes", "jira_comment") if str(first.get(k) or "").strip()}}
    out["addressed"] = [{"n": n, "summary": s} for n, s in sorted(done.items()) if n not in gone]
    out["skipped"] = [{"n": n, "reason": r} for n, r in sorted(gone.items())]
    return out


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
        r = subprocess.run(["git", "-C", wt, "apply", "--index", patch], capture_output=True, text=True)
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
        co = {
            repo: _checkout(
                ctx, key, repo, bases[repo].get("branch", ""),
                next((s.get("title") or "new" for s in steps if s["repo"] == repo and s.get("new_mr")), ""),
            )
            for repo in repos
        }
        labels = step_labels(steps)
        applied = _apply_saved(steps, co)  # продолжение: правка прошлого прогона — без модели
        lines = []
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
        if not lines and not applied:
            return results, sid
        clash = overlaps(ctx, key, steps, bases)
        if clash:
            lines += [
                "",
                "ПЕРЕСЕЧЕНИЕ С МОИМИ ОТКРЫТЫМИ MR (эти файлы уже меняет другой невлитый MR — не делай его работу "
                "заново и не перетирай: нужное там уже есть — используй/дополни по нему; спорное — в skipped с "
                "причиной «пересекается с !N»):",
                *clash,
            ]
            ctx.report(
                key,
                "пересечение плана с моими открытыми MR: " + "; ".join(c.lstrip("- ") for c in clash),
                once=f"task-overlap:{key}:{'|'.join(clash)}",
            )
        data: dict = {}
        if lines:
            data, sid = _turn(
                ctx,
                prompts.render(
                    "task.implement",
                    tools=prompts.tools_note(resumed(eng, sid)),
                    key=key,
                    steps="\n".join(lines),
                    # 22.11 (ревью сессий): ход правки заново исследовал то, что план уже нашёл (история могла уйти
                    # в ротацию/сжатие) — опорные факты плана (файлы, строки) — прямо в задание
                    context=prompts.block(
                        "ОПОРНЫЕ ФАКТЫ ПЛАНА (файлы и строки уже найдены — целиком не перечитывай):\n"
                        + str(plan.get("context") or "")[:6000]
                    )
                    if plan.get("context")
                    else "",
                ),
                sid=sid,
                agent=DEV,
                tag="implement",
                eng=eng,
            )
        # 25.11 (ревью сессий ADAS-55515): dev сказал «Готово» без единой сборки — следующий ход целиком ушёл на две
        # ошибки компиляции. Правка есть, build_check не звали — сборка в этом же ходе, пока контекст правки горячий.
        # Правку из сохранённого патча собирает _land — модель для неё не зовём.
        changed = [
            r for r in repos if r not in applied and co[r][0] and _git(co[r][0], "status", "--porcelain").strip()
        ]
        streams = [os.path.join(tracedir(ctx), f"oc-implement{t}-{ctx.run_id}.jsonl") for t in ("", "-finish")]
        if changed and not ctx.dry_run and not any(work.called_tool(p, "build_check") for p in streams):
            ctx.log.info(f"task {key}: правка в {', '.join(changed)} без build_check — ход «собери и почини»")
            again, sid = _turn(
                ctx,
                prompts.render("task.build_first", repos=", ".join(repo_dir(ctx, co[r][0]) for r in changed)),
                sid=sid,
                agent=DEV,
                tag="buildfirst",
                eng=eng,
            )
            data = merge_report(data, again)
        addressed, skipped = _pick(data, "addressed", "summary"), _pick(data, "skipped", "reason")
        for n, st in enumerate(steps, 1):
            if st["repo"] in applied:
                addressed[n] = st.get("summary") or f"правка прошлого хода из {applied[st['repo']]}"
        if str(data.get("jira_comment", "") or "").strip():
            plan["jira_comment"] = str(data["jira_comment"]).strip()
        if str(data.get("mr_notes", "") or "").strip():
            plan["mr_notes"] = str(data["mr_notes"]).strip()

        def fix_red(repo, wt, why):
            """Красная сборка → один ход «почини» в той же сессии: упавшие тесты и вывод из лога."""
            nonlocal sid
            excerpt = red_excerpt(last_build_log(repo))
            _, sid = _turn(
                ctx,
                prompts.render(
                    "task.fix_red",
                    repo=repo_dir(ctx, wt),
                    repo_abs=wt,
                    why=why,
                    log=excerpt,
                    log_path=last_build_log_path(repo) or "(нет)",
                ),
                sid=sid,
                agent=DEV,
                tag="fixred",
                eng=eng,
            )

        def fix_gate(repo, wt, why):
            """Гейт формулы AW до push красный → один ход «доделай» в той же сессии (config/prompts/aw.md fix_gate)."""
            nonlocal sid
            _, sid = _turn(
                ctx,
                prompts.render("aw.fix_gate", repo=repo_dir(ctx, wt), why=why),
                sid=sid,
                agent=DEV,
                tag="fixgate",
                eng=eng,
            )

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
    return results, sid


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
        tree = subprocess.run(["git", "-C", wt, "write-tree"], capture_output=True, text=True).stdout.strip()
        snap = subprocess.run(
            ["git", "-C", wt, "commit-tree", tree, "-p", "HEAD", "-m", "aw gate snapshot"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(["git", "-C", wt, "reset", "-q"], capture_output=True)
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

    for n in mine:
        if n in skipped:
            results[n - 1]["status"] = f"пропущен: {skipped[n]}"
            if INFRA.search(str(skipped[n])):
                infra(ctx, key, f"{repo}: пропущен пункт — {skipped[n]}")
        elif n not in addressed:
            results[n - 1]["status"] = "кодер не отчитался"
    if not done:
        _discard(wt)
        return
    for n in done:
        results[n - 1]["summary"] = addressed[n]
    if not _git(wt, "status", "--porcelain").strip():
        mark("кодер отчитался, но файлы не изменены", done)
        return
    # патч — до land_check: он сам откатывает чекаут на красном lock (ADAS-54976: патч правки пустой, работа пропала)
    red = os.path.join(tracedir(ctx), f"oc-taskred-{key}-{ctx.run_id}-{repo.rsplit('/', 1)[-1]}.patch")
    try:
        save_patch(wt, red)
    except Exception:  # noqa: BLE001 — патч вспомогательный
        red = ""
    if not ctx.dry_run:
        # пакет из соседнего шага задачи: stable ещё не выпущен — пин на сборку его MR, нет сборки — ждём её
        from orchestrator.agents.care.mr import dep_pin

        # пакет этой задачи запушен в ЭТОМ прогоне — любая найденная сборка его MR старая: ждём новую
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
                    ctx, key, "build", f"{u.name}@{u.project}", f"сборка {u.name} в MR задачи ({src or u.project})",
                    src="task", blocks=True,
                )
            _discard(wt)
            what = "; ".join(f"{u.name}/{u.ver}@{u.chan} не выпущен, сборки MR {src or u.project} ещё нет" for u, src in waiting)
            mark(f"ждём сборку пакета: {what} — не собираю" + (f"; патч правки: {red}" if red else ""), done)
            return
        if repinned:
            ctx.log.info(f"task {key} / {repo}: " + "; ".join(repinned))
            for n in done:
                results[n - 1]["summary"] = f"{results[n - 1].get('summary', '')} ({'; '.join(repinned)})".strip()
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
        gate = aw_gate_local(ctx, key, repo, wt)
        if gate:  # один ход починки по гейту формулы — до push, в той же сессии
            ctx.log.info(f"task {key} / {repo}: гейт формулы до push красный — {gate[:300]} — ход починки")
            fix_gate(repo, wt, gate)
            why = land_check(ctx.settings, repo, wt, ctx.log)
            left = "" if why else aw_gate_local(ctx, key, repo, wt)
            if left:
                ctx.log.info(
                    f"task {key} / {repo}: гейт до push всё ещё красный ({left[:200]}) — пушу, рецепт поставит гейт"
                )
    if why.startswith("сборка красная") and fix is not None:
        # один ход починки: ADAS-52713 — упали тесты, которые кодер сам же дописал; это чинится, а не к человеку
        ctx.log.info(f"task {key} / {repo}: {why} — ход починки")
        fix(repo, wt, why)
        again = land_check(ctx.settings, repo, wt, ctx.log)
        why = again if not again else f"{again} (после хода починки)"
    if why:
        # правка не теряется: патч — в трассы до отката (ADAS-52713: navigation красная, дифф пропал)
        dest = red
        if dest and _git(wt, "status", "--porcelain").strip():  # после хода починки — свежая правка
            try:
                save_patch(wt, dest)
            except Exception:  # noqa: BLE001 — патч вспомогательный, откат важнее
                pass
        _discard(wt)
        if INFRA.search(why):
            infra(ctx, key, f"{repo}: {why}")
        why = why if "не пушу" in why else f"{why} — не пушу"
        mark(why + (f"; патч правки: {dest}" if dest else ""), done)
        return
    title = (
        results[done[0] - 1]["title"] or results[done[0] - 1]["action"][:60]
        if len(done) == 1
        else plan.get("summary") or key
    )
    # ключ — один раз: модель часто сама начинает заголовок с «ADAS-N: »
    title = re.sub(rf"^\s*(?:{re.escape(key)}\s*[:\-—]\s*)+", "", title).strip() or title
    how, mr_ref = work.push_branch_mr(
        ctx,
        repo,
        wt,
        branch,
        f"{key}: {title}",
        ref=f"{repo} ({key})",
        mr_ref=mr_ref,
        mr_title=f"{key}: {title}",
        mr_body=mr_body(key, results, mine, done, base or {}, notes=plan.get("mr_notes", "")),
        seen=session_key(ticket=key),
        target=(base or {}).get("branch", ""),
    )
    # 27.11 (ревью): патч живёт до успешного push — push отклонён / acting не дал: следующий прогон кладёт правку из
    # патча, а не делает её заново (коммит был только в клоне, ensure_repo его сбрасывает)
    kept = f"; патч правки: {red}" if red and os.path.exists(red) else ""
    if how == "dry":
        mark("не запушено" + kept, done)
        return
    if how == "failed":
        mark("push не удался" + kept, done)
        return
    if how == "empty":
        mark("правка не попала в коммит (только сабмодуль или исключённые пути) — не запушено" + kept, done)
        return
    if red and os.path.exists(red):
        os.remove(red)  # запушено — патч не нужен
    mark("запушено", done, mr=mr_ref)


_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z]{1,5})\b")


def overlaps(ctx, key: str, steps: list[dict], bases: dict | None = None) -> list[str]:
    """Файлы из шагов плана, которые уже меняет мой открытый MR той же репы (кроме MR этой задачи и базы, поверх
    которой задача и так строится) — кодом, не надеясь на модель: ADAS-52713 и LMB !150 оба переписывали
    ToPodHostLane в cpp/node/src/convert.cpp, хотя !150 был в блоке «ОТКРЫТЫЕ MR» промпта плана."""
    gl = getattr(getattr(ctx, "services", None), "gitlab", None)
    try:
        mrs = gl.open_mrs() if gl is not None and hasattr(gl, "open_mrs") else []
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
                files = set(gl.changed_files(mid)) if hasattr(gl, "changed_files") else set()
            except Exception:  # noqa: BLE001
                files = set()
            both = sorted(f for f in files if f in want or any(f.endswith("/" + w) for w in want))
            if both:
                out.append(f"- {mid} «{str(m.get('title', ''))[:80]}»: {', '.join(both[:6])}")
    return out
