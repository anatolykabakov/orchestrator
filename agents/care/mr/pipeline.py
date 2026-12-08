"""fix_pipeline — довести СВОЙ MR до мёржабл (план §13; local_coder fix-pipeline).

Упорядоченные действия ближайшего MR:
  1. rebase — ВСЕГДА, если отстаёт от target: без конфликтов — GitLab API; с конфликтом в
     lockfile (conan.lock, merge=binary) — локально, механически, push --force-with-lease; конфликт
     в коде — merge target в ветку, конфликты разрешает модель одним ходом, build-gate, обычный push
     (чужая история не переписывается). После этого ход окончен;
  2. красный CI:
       • инфра-флейк → retry — детерминированно;
       • код-поломка → ход кодера в СЕССИИ ЗАДАЧИ (она знает, что меняла): причина по трейсу
         и правка одним ходом → build-gate → push. Чужой MR (--mr) — своя сессия по MR.
Инфра-ветка/механический rebase — 0 LLM. Дорогой кодер — только на код-поломку.
Всё наружу — под acting-гейтом.
"""

from __future__ import annotations

import fnmatch

from orchestrator.core import ForEach, Limit
from orchestrator.core import registry
from orchestrator.core.errors import SkipItem
from orchestrator.services.vcs.repo import build_ok, precommit_fix, repo_lock
from orchestrator.services.vcs.repo import discard, touched_locks
from orchestrator.services.vcs.repo import git as run_git
from orchestrator.services.gitlab_api.live import trace_errors
from orchestrator.agents.care.mr import bump_deps as BD
from orchestrator.agents import prompts, work
from orchestrator.agents.care.mr.lint import _lint_fix  # noqa: F401 — реэкспорт
from orchestrator.agents.care.mr.merge import _TRIED, _rebase  # noqa: F401 — реэкспорт
from orchestrator.agents.taskctx import (
    coder_turn,
    lockdir,
    open_task_session,
    parent_ticket,
    repo_dir,
    session_key,
    resumed,
)


def _fix_msg(diagnosis: str) -> str:
    """Сообщение коммита из строки cause: диагноза (без AI-атрибуции): заголовок до 72 знаков по границе слова, причина
    целиком — в теле (27.11 lmb!195: «fix: включение … при незакр» — обрезано посреди слова, причины не видно)."""
    for ln in (diagnosis or "").splitlines():
        if ln.strip().lower().startswith("cause:"):
            cause = ln.split(":", 1)[1].strip()
            head = cause if len(cause) <= 67 else cause[:67].rsplit(" ", 1)[0].rstrip(",;:—-") + "…"
            return f"fix: {head}" + (f"\n\n{cause}" if head != cause else "")
    return "fix: resolve red CI"


def reverted_own(mr_diff: str, fix_diff: str) -> list[str]:
    """Строки, которые правка CI удаляет, хотя их добавил сам MR, — починка откатом того, о чём MR (27.11 lmb!195:
    fix-pipeline выключил cap_span_to_observation, ради которого MR и был, и написал об этом только в CHANGELOG)."""

    def body(diff: str, sign: str) -> set[str]:
        return {
            ln[1:].strip()
            for ln in (diff or "").splitlines()
            if ln.startswith(sign) and not ln.startswith(sign * 3) and len(ln[1:].strip()) >= 4
        }

    return sorted(body(mr_diff, "+") & body(fix_diff, "-"))


def _note(ctx, mr, kind, text):
    """Действие пайплайна в журнал (память по задаче теперь в сессиях opencode)."""
    ctx.ledger.audit(f"fix_pipeline.{kind}", mr["id"], "note", text[:200], run_id=ctx.run_id)


def _first_line(text: str, n: int = 140) -> str:
    ln = next((x.strip() for x in (text or "").splitlines() if x.strip()), "")
    return ln[:n] + ("…" if len(ln) > n else "")


def _human(ctx, mr, why: str):
    """Не смогли — к человеку: ❗ в уведомление (раз на head MR) и SkipItem."""
    ctx.report(mr, f"❗ к тебе: {why}", once=f"fp:{mr['id']}@{mr.get('sha', '')[:12]}:{why[:40]}")
    raise SkipItem(f"{mr['id']}: {why}; к человеку")


def _to_play(ctx, mr) -> list[dict]:
    """Ручные джобы MR, которые нажимаем сами (`fix_pipeline.play_manual`: проект/glob → имена
    джоб; `*` — все проекты): adcu_soc_sw — сборка, пакеты — cpp_publish (экспериментальный
    conan-пакет `@atom/mr-<iid>`). Только ставшие активными (status=manual) и один раз на head."""
    rules = ctx.settings.get("fix_pipeline.play_manual", {}) or {}
    names = {n for pat, ns in rules.items() if fnmatch.fnmatch(mr["project"], pat) for n in ns or []}
    gl = ctx.services.gitlab
    if not names:
        return []
    sha = mr.get("sha", "")[:12]
    return [
        j
        for j in gl.manual_jobs(mr["id"])
        if j["name"] in names and not ctx.ledger.done("fp_play", f"{mr['id']}@{sha}:{j['name']}")
    ]


def _play_manual(ctx, mr, jobs) -> list[str]:
    gl, sha = ctx.services.gitlab, mr.get("sha", "")[:12]
    played = []
    for j in jobs:
        ctx.effect(
            f"play manual job «{j['name']}»",
            mr["id"],
            lambda j=j: gl.play_job(mr["id"], j["id"]),
            audit="fix_pipeline.play",
            detail=j["name"],
            mark=("fp_play", f"{mr['id']}@{sha}:{j['name']}"),
        )
        if ctx.dry_run:
            ctx.ledger.audit("fix_pipeline.play", mr["id"], "dry", j["name"], run_id=ctx.run_id)
        played.append(j["name"])
    return played


def _awaited(ctx, mr) -> str:
    """Отложенный шаг задачи ждёт сборку пакета из этого MR (open_items: build, src=task, ref «пакет@проект»)
    → тикет; нет — ''."""
    from orchestrator.services import units
    from orchestrator.agents.care.tickets import open_items as OI

    unit = units.unit(mr)
    if unit.startswith("mr:"):
        return ""
    for p in OI.open_list(ctx.ledger, unit):
        if p["kind"] == "build" and p.get("src") == "task" and p["ref"].partition("@")[2] == mr.get("project"):
            return unit
    return ""


def _rebase_needed(ctx, gl, mr) -> str:
    """Отстал от target — ребейзим не всегда: каждый ребейз — новый CI и сборка (~25 мин). Нужен, если
    конфликт, CI красный, GitLab требует ребейз для мержа (need_rebase) или fix_pipeline.rebase=always.
    → причина или ''."""
    if not gl.is_behind(mr["id"]):
        return ""
    waits = _awaited(ctx, mr)
    if waits:
        # 04.12 ADAS-52487: слияние master в tsr!82/tlr!61 дало новый head — сборка, которой ждал шаг adcu, устарела,
        # шаг ждал второй раз. Пока потребитель не сел — target не вливаем: CI MR идёт по своему head, мерж подождёт
        ctx.log.info(f"{mr['id']}: отстал от target, но {waits} ждёт его сборку — слияние после посадки")
        return ""
    if ctx.settings.get("fix_pipeline.rebase", "needed") == "always":
        return "отстал"
    if mr.get("has_conflicts"):
        return "конфликт с target"
    if mr.get("merge_status") == "need_rebase":
        return "GitLab требует ребейз для мержа"
    ci = gl.ci(mr["id"])
    if ci["status"] == "failed":
        # 26.11 (ревью сессий navigation!430): три ребейза за ночь при «падает у всех — static_analysis» — каждый
        # ребейз ~25 мин CI без шанса на зелёный. Все красные джобы красные и у других MR — ребейз не поможет
        failed = ci.get("failed") or []
        if failed and not ci.get("net"):
            from orchestrator.agents.care.mr.scenarios import failing_elsewhere

            need = int(ctx.settings.get("scenarios.common_min", 2))
            try:
                shared = {n for n, refs in failing_elsewhere(ctx, gl, mr, failed).items() if len(refs) >= need}
            except Exception:  # noqa: BLE001 — нет данных о других MR: решаем как раньше
                shared = set()
            if shared and set(failed) <= shared:
                return ""
        return "CI красный"
    return ""


def _done(mr, action, pushed=False, **kw) -> dict:
    return {"mr": mr["id"], "actions": [action], "diagnose_steps": 0, "pushed": pushed, **kw}


# --- шаги доводки MR: (имя, нужен(ctx, gl, mr) → причина/данные или пусто, сделать(..., данные)) -----
# Отбор MR и выполнение — по одному списку: MR берём, если нужен хоть один шаг; делаем первый нужный.
# Запросы к GitLab между «нужен» и «сделать» не дублируются — кэш в GitlabLive (CACHE_TTL).


def _do_rebase(ctx, gl, mr, why):
    """Отстал от target и ребейз нужен (_rebase_needed). Без конфликтов — серверный (GitLab API);
    конфликт в lockfile — локально, механическое слияние; конфликт в коде — merge target в ветку,
    конфликты разрешает модель (автор MR), затем build-gate; не вышло — к человеку."""
    ctx.log.info(f"{mr['id']}: ребейз — {why}")
    from orchestrator.core.slots import session_chain

    # порядок локов везде «сессия → репа» (как в gitlab-comments и task): иначе взаимная блокировка
    # (аудит ponytail 15.11: fix-pipeline держал репу и ждал сессию, gitlab-comments — наоборот)
    with session_chain(session_key(mr), lockdir(ctx)), repo_lock(lockdir(ctx), mr["project"]):
        done, note = _rebase(ctx, mr)
    if not done and note.startswith(_TRIED):
        # пару head уже пробовали (итог — к человеку раньше): не пишем в журнал/канал каждые 20 мин
        # (14–15.11: 78 записей «уже пробовали N мин назад» по !2841 и !254) — пропуск до нового push
        raise SkipItem(f"{mr['id']}: {note}")
    ctx.ledger.audit(
        "fix_pipeline.rebase",
        mr["id"],
        "ok" if done and not ctx.dry_run else ("dry" if done else "human"),
        note[:80],
        run_id=ctx.run_id,
    )
    _note(ctx, mr, "rebase", f"{mr['id']}: {note}")
    if not done:
        _human(ctx, mr, f"ребейз на {mr.get('target') or 'target'} не вышел — {note}")
    ctx.report(mr, f"{'слил' if note.startswith('merge') else 'ребейз'}: {note}, push")
    return _done(mr, "merge" if note.startswith("merge") else "rebase", pushed=not ctx.dry_run)


def _do_bump(ctx, gl, mr, bumps):
    """Свежий пакет из моего MR / стабильный тег влитого — пин, lock скриптом, push (bump_deps).
    До разбора CI: красный CI часто лечится новой версией зависимости, не кодером."""
    with repo_lock(lockdir(ctx), mr["project"]):
        note = BD.apply(ctx, mr, bumps)
    _note(ctx, mr, "bump", f"{mr['id']}: {note}")
    return _done(mr, "bump", pushed=not ctx.dry_run)


def _need_play(ctx, gl, mr):
    if gl.ci(mr["id"])["status"] == "failed":
        return []
    jobs = _to_play(ctx, mr)
    if jobs and not ctx.dry_run:
        from orchestrator.agents.taskctx import work_pending

        busy = work_pending(ctx, mr)
        if busy:  # head вот-вот сменится — сборка TDA4 (~20 мин) впустую; нажмём на новом head
            ctx.log.info(f"fix_pipeline {mr['id']}: play отложен — {busy}")
            return []
    return jobs


def _do_play(ctx, gl, mr, jobs):
    """CI не красный, активна ручная джоба из play_manual (сборка adcu, cpp_publish) — нажать."""
    names = _play_manual(ctx, mr, jobs)
    _note(ctx, mr, "play", f"{mr['id']}: {', '.join(names)}")
    # рутина на каждый новый head (сборка adcu, cpp_publish) — в лог, не в канал: в канал — только то, что
    # требует внимания (красный CI, «к тебе»)
    ctx.log.info(f"fix_pipeline {mr['id']}: нажал " + ", ".join(f"«{n}»" for n in names))
    return _done(mr, "play")


def _need_retry(ctx, gl, mr):
    """Упавшая джоба из `fix_pipeline.retry_jobs` (проект/glob → шаблоны имён по порядку): HIL-прогоны
    на стенде (adcu `auto_tests::neo-*`) падают по состоянию стенда, а не кода — их достаточно
    перезапустить. Порядок шаблонов — порядок перезапуска: пока раньшая джоба списка идёт или ждёт,
    позднюю (гейт по её результату, `test-status::*`) не трогаем. Не больше `max_job_retries` на
    (head, имя джобы)."""
    rules = ctx.settings.get("fix_pipeline.retry_jobs", {}) or {}
    pats = [p for proj, ps in rules.items() if fnmatch.fnmatch(mr["project"], proj) for p in ps or []]
    if not pats:
        return None
    jobs = gl.jobs(mr["id"])
    limit = int(ctx.settings.get("fix_pipeline.max_job_retries", 2))
    sha = mr.get("sha", "")[:12]
    for pat in pats:
        mine = [j for j in jobs if fnmatch.fnmatch(j["name"], pat)]
        if any(j["status"] in ("running", "pending", "created", "waiting_for_resource") for j in mine):
            return None  # перезапущенная раньше джоба ещё идёт — ждём её, гейты после
        for j in mine:
            if j["status"] != "failed":
                continue
            tries = int(ctx.ledger.get_state(f"fp_retry.{mr['id']}@{sha}:{j['name']}", "0") or 0)
            if tries < limit:
                return j
    return None


def _do_retry(ctx, gl, mr, job):
    from orchestrator.core import autonomy

    if not autonomy.does(ctx, "retry_ci", owner=False):
        _human(ctx, mr, f"упала «{job['name']}» — перезапуск по рамкам автономии решаешь ты")
        return _done(mr, "ask_retry")
    sha = mr.get("sha", "")[:12]
    key = f"fp_retry.{mr['id']}@{sha}:{job['name']}"
    tries = int(ctx.ledger.get_state(key, "0") or 0) + 1
    if ctx.effect(
        f"retry job «{job['name']}» ({tries})",
        mr["id"],
        lambda: gl.retry_job(mr["id"], job["id"]) or True,
        audit="fix_pipeline.retry_job",
        detail=job["name"],
    ):
        ctx.ledger.set_state(key, str(tries))
    if ctx.dry_run:
        ctx.ledger.audit("fix_pipeline.retry_job", mr["id"], "dry", job["name"], run_id=ctx.run_id)
    ctx.report(mr, f"перезапустил «{job['name']}» (попытка {tries})")
    return _done(mr, "retry_job")


def _need_ci(ctx, gl, mr):
    ci = gl.ci(mr["id"])
    return ci if ci["status"] == "failed" else None


def _do_ci(ctx, gl, mr, ci):
    """Красный CI: упал lock-check → нажать lock-update; инфра → retry; lint → clang-format;
    код → кодер в сессии задачи."""
    lock_failed = [
        f
        for f in ci.get("failed") or []
        if fnmatch.fnmatch(f, ctx.settings.get("fix_pipeline.lock_check_job", "*lock-check*"))
    ]
    if lock_failed:
        return _lock_update(ctx, gl, mr, lock_failed)
    from orchestrator.agents.care.mr.scenarios import common_failure

    # сетевой сбой в джобе (pypi/apt/registry) — перезапуск, даже если у других MR то же самое: сеть общая
    common = "" if ci.get("net") else common_failure(ctx, gl, mr, ci.get("failed") or [])
    if common:  # та же джоба красная у других — не код этого MR: ни кодера, ни перезапусков (сводка — мне)
        return _done(mr, "common_failure", why=common)
    if ci.get("kind") == "infra":
        # потолок на head, как у _do_retry: «инфра» — эвристика по имени джобы, и стабильно падающая
        # cpp_publish/docs перезапускалась каждые 20 мин (аудит ponytail, M4: navigation!403 — 3 раза за 1,5 ч)
        rkey = f"fp_retry_pipeline.{mr['id']}@{mr.get('sha', '')[:12]}"
        tries = int(ctx.ledger.get_state(rkey, "0") or 0)
        if tries >= int(ctx.settings.get("fix_pipeline.max_job_retries", 2)):
            _human(
                ctx,
                mr,
                f"CI падает и после {tries} перезапусков ({', '.join(ci.get('failed') or [])[:120]}) — "
                "похоже, не инфра",
            )
        if ctx.effect(
            "retry pipeline",
            mr["id"],
            lambda: gl.retry_pipeline(mr["id"]) or True,
            audit="fix_pipeline.retry",
            detail="infra flake",
        ):
            ctx.ledger.set_state(rkey, str(tries + 1))
        if ctx.dry_run:
            ctx.ledger.audit("fix_pipeline.retry", mr["id"], "dry", "infra flake", run_id=ctx.run_id)
        ctx.report(mr, f"перезапустил пайплайн (инфра: {', '.join(ci.get('failed') or [])[:120]})")
        return _done(mr, "retry")
    # Дедуп по head-sha на cooldown (fix_pipeline.retry_after, 4ч): проваленная попытка (кодер, туннель,
    # сборка) не сжигает head навсегда, но и не зацикливает пуши. Метка ДО попытки (live).
    tag = f"{mr['id']}@{mr.get('sha', '')}"
    if not ctx.dry_run:
        age = ctx.ledger.age("fp_push", tag)
        if age is not None and age < ctx.settings.get("fix_pipeline.retry_after", 4 * 3600):
            raise SkipItem(f"{mr['id']}: этот head уже пробовали фиксить {int(age // 60)} мин назад — жду новый push")
        # 26.11 (ревью сессий !2918, navigation!430): тот же пайплайн и те же джобы — кодер каждые 4 ч приходил
        # к тому же «кода нет» (5 кругов за день). На (head, пайплайн) — не больше 2 попыток, дальше ждём push/CI
        nkey = f"fp_push_n.{tag}@{ci.get('pipeline_id', '')}"
        n = int(ctx.ledger.get_state(nkey, "0") or 0)
        if n >= int(ctx.settings.get("fix_pipeline.max_fix_per_pipeline", 2)):
            raise SkipItem(f"{mr['id']}: на этом пайплайне уже {n} попытки — жду новый push или пайплайн")
        ctx.ledger.set_state(nkey, str(n + 1))
        ctx.ledger.mark("fp_push", tag)
    if ci.get("kind") == "lint":
        # 08.12 adcu!3047: в pre-commit репы clang-format нет («как в CI не получить») — а в CI есть кнопка,
        # которая форматирует и коммитит сама
        pat = ctx.settings.get("fix_pipeline.style_apply_job", "*style-apply*")
        if _ci_fixer(ctx, gl, mr, ci.get("failed") or [], pat, "style-apply", "CI отформатирует и закоммитит"):
            return _done(mr, "style-apply")
        changed = _lint_fix(ctx, mr)
        _note(ctx, mr, "lint-fix", f"{mr['id']}: {', '.join(changed)}" if changed else mr["id"])
        ctx.report(mr, f"lint-fix (clang-format, pre-commit): {len(changed)} файл(ов), push")
        return _done(mr, "lint-fix", pushed=not ctx.dry_run, files=changed)
    from orchestrator.core.slots import session_chain

    # код → кодер; конфликт с target не блокирует. Порядок локов «сессия → репа» (см. _do_rebase)
    with session_chain(session_key(mr), lockdir(ctx)), repo_lock(lockdir(ctx), mr["project"]):
        return _code_fix(ctx, mr, [])


def _lock_update(ctx, gl, mr, lock_failed):
    """Упала проверка lockfile → нажать ручную lock-update: CI перегенерирует lock и закоммитит
    (CI Robot), новый пайплайн. Раз на head MR; кнопки нет — к человеку."""
    pat = ctx.settings.get("fix_pipeline.lock_update_job", "*lock-update*")
    if not _ci_fixer(ctx, gl, mr, lock_failed, pat, "lock-update", "CI перегенерирует lock", mark="fp_lockupd"):
        _human(ctx, mr, f"{', '.join(lock_failed)} упал, а ручной джобы обновления lock нет")
    return _done(mr, "lock-update")


def _ci_fixer(ctx, gl, mr, failed, pat: str, kind: str, what: str, mark: str = "") -> bool:
    """Ручная джоба CI, которая сама чинит и коммитит (CI Robot): conan-lock-update, code-style-apply. Раз на head
    MR — нажать; уже нажимал — SkipItem (ждём её коммит). → False — такой кнопки в пайплайне нет."""
    tag, mark = f"{mr['id']}@{mr.get('sha', '')[:12]}", mark or f"fp_{kind}"
    if ctx.ledger.done(mark, tag):
        raise SkipItem(f"{mr['id']}: {', '.join(failed)} упал, {kind} на этом head уже нажимал — жду")
    job = next((j for j in gl.manual_jobs(mr["id"]) if fnmatch.fnmatch(j["name"], pat)), None)
    if not job:
        return False
    ctx.effect(
        f"play manual job «{job['name']}»",
        mr["id"],
        lambda: gl.play_job(mr["id"], job["id"]),
        audit=f"fix_pipeline.{kind.replace('-', '_')}",
        detail=job["name"],
        mark=(mark, tag),
    )
    _note(ctx, mr, kind, f"{mr['id']}: {', '.join(failed)} → {job['name']}")
    ctx.report(mr, f"{', '.join(failed)} упал — нажал «{job['name']}» ({what})")
    return True


def _do_subdrift(ctx, gl, mr, paths):
    """Указатель подмодуля в MR откатил бот CI (lint-коммит) — вернуть кодом и запушить (agents/care/subdrift)."""
    from orchestrator.services.vcs.repo import checkout_path
    from orchestrator.agents.care.mr import subdrift

    if not ctx.dry_run:  # на этот head — один раз, чем бы ни кончилось
        ctx.ledger.mark("subdrift", f"{mr['id']}@{mr.get('sha', '')}")
    with repo_lock(lockdir(ctx), mr["project"]):
        repo = checkout_path(ctx.settings, mr["project"])

        def rollback(path, new, old):  # указатель бота — откат назад: new — предок old в репе подмодуля
            sub = subdrift.sub_project(repo, f"origin/{mr.get('branch', '')}", path, mr["project"])
            try:
                return bool(sub and new and new != old and gl.is_ancestor(sub, new, old))
            except Exception:  # noqa: BLE001 — не проверить: не трогаем
                return False

        fixed, sha = subdrift.restore(
            repo, mr.get("branch", ""), mr.get("target") or "master", paths, dry=ctx.dry_run, rollback=rollback
        )
    if not fixed:
        mixed = subdrift.bot_touched(
            checkout_path(ctx.settings, mr["project"]), mr.get("branch", ""), mr.get("target") or "master", paths
        )
        if not mixed:  # указатель двигали только люди/задача — намеренно, бот не откатывал: молчим
            raise SkipItem(f"{mr['id']}: указатели подмодулей ({', '.join(paths)}) сдвинуты намеренно — не трогаю")
        paths = mixed
        # 22.11 (ревью сессий ADAS-55324): MR молча пропускался, а кодер правкой файлов gitlink вернуть не может
        ctx.report(
            mr,
            f"❗ к тебе: указатель подмодуля ({', '.join(paths)}) в MR сдвинут не только ботом CI — сам не возвращаю; "
            "вернуть: `git update-index --cacheinfo 160000,<sha>,<путь>` и коммит, или подтвердить новый указатель",
            once=f"subdrift:{mr['id']}:{mr.get('sha', '')}",
        )
        raise SkipItem(f"{mr['id']}: указатели подмодулей ({', '.join(paths)}) менял не только бот CI — не трогаю")
    ctx.report(
        mr,
        f"вернул указатели подмодулей, откатанные коммитом CI: {', '.join(fixed)}" + (f" ({sha[:9]})" if sha else ""),
    )
    return _done(mr, "subdrift", pushed=bool(sha))


def _need_subdrift(ctx, gl, mr):
    from orchestrator.agents.care.mr import subdrift

    key = f"{mr['id']}@{mr.get('sha', '')}"
    # на этот head уже проверяли (сделали или чисто) — без /changes (полный дифф) каждый отбор (ревью 26.11)
    if ctx.ledger.done("subdrift", key) or ctx.ledger.done("subdrift_clean", key):
        return []
    paths = subdrift.need(ctx, gl, mr) or []
    if not paths and not ctx.dry_run:
        ctx.ledger.mark("subdrift_clean", key)
    return paths


def _need_subfollow(ctx, gl, mr):
    """Указатели подмодулей, которые MR меняет, — за MR подмодуля (agents/care/mr/subdrift.follow_plan). План — раз в
    SUBFOLLOW_S на head: состояние MR подмодуля меняется без нового head этого MR (подмодуль влили)."""
    import time as _t

    from orchestrator.agents.care.mr import subdrift
    from orchestrator.services.vcs.repo import checkout_path

    key = f"subfollow.checked.{mr['id']}@{mr.get('sha', '')}"
    if _t.time() - float(ctx.ledger.get_state(key, "0") or 0) < SUBFOLLOW_S:
        return []
    paths = subdrift.need(ctx, gl, mr) or []
    plan = []
    if paths:
        from orchestrator.services.vcs.checkout import RepoBusy

        repo = checkout_path(ctx.settings, mr["project"])
        try:  # отбор MR не ждёт чужую сборку: занято — проверим следующим прогоном (без отметки «проверено»)
            with repo_lock(lockdir(ctx), mr["project"], wait=False):
                subdrift._git(repo, "fetch", "-q", "origin", mr.get("branch", ""))
                plan = subdrift.follow_plan(
                    repo,
                    mr.get("branch", ""),
                    mr.get("target") or "master",
                    paths,
                    gl,
                    mr["project"],
                    parent_ticket(mr),
                )
        except RepoBusy:
            return []
    if not ctx.dry_run:
        ctx.ledger.set_state(key, str(_t.time()))
    return plan


SUBFOLLOW_S = 1800


def _do_subfollow(ctx, gl, mr, plan):
    """Указатели — за MR подмодуля: влит → его merge-коммит, открытый той же задачи ушёл вперёд → его вершина;
    закрыт / осиротел — тебе (сам не меняю)."""
    from orchestrator.agents.care.mr import subdrift
    from orchestrator.services.vcs.repo import checkout_path

    moves = [x for x in plan if x["new"]]
    for x in plan:
        if not x["new"]:
            ctx.report(
                mr,
                f"❗ к тебе: подмодуль {x['path']} указывает на {x['old'][:9]} — {x['why']}; сам не меняю",
                once=f"subfollow:{mr['id']}:{x['path']}:{x['old'][:12]}",
            )
    if not moves:
        return _done(mr, "subfollow", pushed=False)
    msg = "Подмодули — за их MR\n\n" + "\n".join(
        f"- {x['path']} → {x['new'][:9]} (было {x['old'][:9]}): {x['why']}" for x in moves
    )
    if ctx.dry_run:
        ctx.log.info(f"[dry] {mr['id']}: {msg}")
        return _done(mr, "subfollow", pushed=False)
    with repo_lock(lockdir(ctx), mr["project"]):
        sha = subdrift.commit_pointers(
            checkout_path(ctx.settings, mr["project"]),
            mr.get("branch", ""),
            [(x["path"], x["new"]) for x in moves],
            msg,
        )
    ctx.ledger.audit(
        "git.push", mr["project"], "ok", f"{mr.get('branch', '')} → {sha[:12]} (подмодули)", run_id=ctx.run_id
    )
    ctx.report(mr, "; ".join(f"{x['path']} → {x['new'][:9]} ({x['why']})" for x in moves) + f" — коммит {sha[:9]}")
    return _done(mr, "subfollow", pushed=True)


STEPS = (
    ("subfollow", _need_subfollow, _do_subfollow),
    ("subdrift", _need_subdrift, _do_subdrift),
    ("rebase", _rebase_needed, _do_rebase),
    ("bump", lambda ctx, gl, mr: BD.plan(ctx, mr), _do_bump),
    ("play", _need_play, _do_play),
    ("retry_job", _need_retry, _do_retry),
    ("ci", _need_ci, _do_ci),
)


def _held(ctx, mr) -> bool:
    """MR на паузе (inbox/hold: «пока ничего не правьте») — CI не чиним и не ребейзим."""
    from orchestrator.agents.inbox import hold

    h = hold.active(ctx, mr)
    if h:
        ctx.log.info(f"{mr['id']}: на паузе по просьбе {h.get('who', '?')} — не трогаю")
    return bool(h)


def select_mrs(ctx, _params):
    gl = ctx.services.gitlab
    projects = ctx.settings.get("review.projects", [])
    targeted = bool(gl.targets)  # явный --mr: чиним и чужой MR (не требуем авторства)
    if targeted:
        mrs = gl.open_mrs(projects or None)
    else:
        # полный обход раз в час (target ушёл вперёд — событием не видно); между ними — MR с событием CI / мержа
        from orchestrator.agents.care.events import wake
        from orchestrator.agents.inbox.gitlab import _by_id

        g = wake.gate(ctx, "fix-pipeline")
        if g is None:
            return []
        full, keys = g
        mrs = gl.open_mrs(projects or None) if full else _by_id(ctx, gl, keys)
    cands = [
        m
        for m in mrs
        if (targeted or m.get("mine")) and not _held(ctx, m) and any(need(ctx, gl, m) for _, need, _ in STEPS)
    ]
    ctx.log.info(f"MR к доводке: {len(cands)}")
    return cands


def fix_pipeline_one(ctx, mr):
    """Первый нужный шаг из STEPS; после него ход по MR закончен (CI перезапустится на новом head)."""
    gl = ctx.services.gitlab
    # пустой MR (ветка совпала с target): ребейзить и чинить нечего — пуш только гонял бы CI
    if gl.is_empty(mr["id"]):
        raise SkipItem(f"{mr['id']}: в MR нет изменений — пропуск (закрыть или наполнить — человеку)")
    for name, need, do in STEPS:
        arg = need(ctx, gl, mr)
        if not arg:
            continue
        if name != "bump":
            return do(ctx, gl, mr, arg)
        try:  # бамп не вышел (не зафетчилось, lock не собрался) — MR не стопорим: дальше play/retry/ci
            return do(ctx, gl, mr, arg)
        except SkipItem as e:
            ctx.log.info(f"{mr['id']}: бамп не вышел ({e}) — следующий шаг")
    raise SkipItem(f"{mr['id']}: зелёный и свежий — делать нечего")


def _code_fix(ctx, mr, actions):
    """Починка CI ходом кодера в сессии задачи — под локом сессии (архитектура c)."""
    from orchestrator.core.slots import session_chain

    with session_chain(session_key(mr), lockdir(ctx)):
        return _code_fix_locked(ctx, mr, actions)


def _code_fix_locked(ctx, mr, actions):
    gl, git = ctx.services.gitlab, ctx.services.git
    wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
    if not wt:
        raise SkipItem(f"{mr['id']}: не удалось подготовить чекаут для фикса")
    job, raw = gl.failed_trace(mr["id"])  # имя и стадия упавшей джобы — модель не угадывает, что упало (аудит 21.11)
    # цельный трейс не влазит в окно — отфильтрованные строки ошибок.
    trace = trace_errors(raw) if raw else "(трейс пуст)"
    if job:
        trace = f"упала джоба {job.get('name', '?')} (стадия {job.get('stage', '?')})\n{trace}"
    key = session_key(mr)  # свой MR → сессия задачи; чужой (--mr) → своя по MR
    eng = ctx.services.engine
    sid, prefix = open_task_session(ctx, key, parent_ticket(mr), mr, "pipeline-ctx", eng=eng)
    runbook, sent = prompts.runbooks_once(
        ctx, sid, [ctx.services.usecase_runbooks.item("fix_pipeline"), ctx.services.runbooks.item(mr["project"])]
    )
    rules, sent2 = prompts.rules(ctx, sid, "fix_pipeline.fix_ci_rules", "Правила починки CI")
    coder_msg = prompts.render(
        "fix_pipeline.fix_ci",
        tools=prompts.tools_note(resumed(eng, sid)),
        context=prefix,
        rules=rules,
        runbook=runbook,
        mr=mr["id"],
        sha=mr.get("sha", "")[:8],
        trace=trace,
        repo_dir=repo_dir(ctx, wt.path),
    )
    final, sid = coder_turn(ctx, coder_msg, key=key, sid=sid, repo_path=wt.path, tag="pipeline", eng=eng)
    prompts.mark_sent(ctx, sid, sent + sent2)
    if sid:
        ctx.ledger.audit("fix_pipeline.opencode", mr["id"], "ok", sid, run_id=ctx.run_id)
    diagnosis = (final or "").strip()
    locks = touched_locks(wt.path)
    if locks:  # lock — только скрипт/CI (conan-lock-update), не модель
        discard(wt.path, wt.remote_sha)
        _human(
            ctx,
            mr,
            f"кодер правил lock-файл ({', '.join(locks)}) — не пушу; lock перегенерирует скрипт/conan-lock-update",
        )
    files = work.commit(ctx, wt, _fix_msg(diagnosis))  # opencode не коммитит — коммитим сами
    if not files:
        ctx.log.warn(f"{mr['id']}: кодер не дал правок — {final[:160]}")
        _human(ctx, mr, "CI красный, кодер не дал правок")
    precommit_fix(wt.path, files, ctx.log, amend=True)  # стиль репы, не блокирует
    try:
        undone = reverted_own(gl.diff(mr["id"]), run_git(wt.path, "diff", "HEAD~1", "HEAD").stdout)
    except Exception:  # noqa: BLE001 — проверка вспомогательная
        undone = []
    if undone:  # чинит CI, откатывая сам MR, — решать человеку, не пушим
        failed = (job or {}).get("name") or "CI"
        discard(wt.path, wt.remote_sha)
        _human(
            ctx,
            mr,
            f"{failed} красный; кодер чинит откатом части самого MR ({'; '.join(x[:60] for x in undone[:3])}) — не пушу, "
            f"решать тебе. Диагноз: {_first_line(diagnosis)}",
        )
    if not build_ok(ctx.settings, mr["project"], wt.path, ctx.log):
        _human(ctx, mr, "CI красный, правка кодера не собирается — не пушу")

    # сборка — мягкий гейт ПОСЛЕ коммита (правка уже в коммите, pre-commit дописал в него стиль)
    res = work.push(ctx, mr, wt, seen=key)
    if res is False:
        _human(ctx, mr, "push фикса CI отклонён (ветку двигали?)")
    pushed = bool(res)
    actions.append("code-fix")
    ctx.ledger.audit(
        "fix_pipeline.code_fix",
        mr["id"],
        "ok" if pushed else "dry",
        diagnosis[:60],
        run_id=ctx.run_id,
    )
    _note(ctx, mr, "code-fix", diagnosis[:200])
    ctx.report(mr, f"починил CI ({len(files)} файл(ов)), push: {_first_line(diagnosis)}")
    return {
        "mr": mr["id"],
        "actions": actions,
        "diagnose_steps": 0,
        "pushed": pushed,
        "files": files,
    }


def report(ctx, results):
    results = [r for r in results if r]
    acts = [a for r in results for a in r["actions"]]
    diag = sum(r["diagnose_steps"] for r in results)
    ctx.log.info(f"fix-pipeline готово: MR={len(results)} " f"actions={acts} diagnose_tool_calls={diag}")
    return {"mrs": len(results), "actions": acts, "diagnose_steps": diag, "details": results}


fix_pipeline = registry.pipeline(
    "fix_pipeline",
    [
        select_mrs,
        Limit(lambda ctx: ctx.settings.get("review.max_mrs_per_run", 3)),
        ForEach(fix_pipeline_one, on_error="collect"),
        report,
    ],
)
