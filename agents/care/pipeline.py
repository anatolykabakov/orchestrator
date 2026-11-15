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
import os
import re
import shutil
import subprocess
import sys

from ...core import ForEach, Limit, Produce
from ...core import registry
from ...core.errors import SkipItem
from ...services import build_ok, lock_update, precommit_fix, repo_lock
from ...services.repo import build_configured, discard, last_build_log, touched_locks
from ...services.gitlab_live import trace_errors
from . import bump_deps as BD
from .. import prompts, work
from ..taskctx import (
    engine,
    coder_turn,
    lockdir,
    open_task_session,
    parent_ticket,
    repo_dir,
    session_key,
    resumed,
)

def _fix_msg(diagnosis: str) -> str:
    """Сообщение коммита из строки cause: диагноза (без AI-атрибуции)."""
    for ln in (diagnosis or "").splitlines():
        if ln.strip().lower().startswith("cause:"):
            return "fix: " + ln.split(":", 1)[1].strip()[:70]
    return "fix: resolve red CI"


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


_CXX = (".cpp", ".hpp", ".h", ".cc", ".cxx", ".hh")


def _pinned_cf_version(wt_path: str) -> str:
    """Версия clang-format, которую пинит CI — из .pre-commit-config.yaml (mirrors-clang-format)."""
    cfg = os.path.join(wt_path, ".pre-commit-config.yaml")
    if not os.path.exists(cfg):
        return ""
    with open(cfg, encoding="utf-8") as f:
        m = re.search(r"mirrors-clang-format.*?rev:\s*v?([0-9][0-9.]*)", f.read(), re.S)
    return m.group(1) if m else ""


def _clang_format_bin(ver: str, log=None) -> str:
    """Бинарь clang-format ТОЧНО версии ver (= CI). Ставим wheel в user-site, если надо.
    Возвращает путь или '' — вызывающий трактует '' как fail-closed (к человеку)."""

    def _match(path):
        if not path:
            return False
        try:
            out = subprocess.run(
                [path, "--version"], capture_output=True, text=True, timeout=30
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return False
        return ver in out

    def _wheel_bin():
        # бинарь из самого wheel (clang_format/data/bin): ~/.local/bin/clang-format бывает битым симлинком —
        # в контейнере он смотрел на pipx хоста (/home/gmktec/.local/share/pipx/…), navigation!254 ушёл к человеку
        try:
            import importlib

            mod = importlib.import_module("clang_format")
            importlib.reload(mod)
            return os.path.join(os.path.dirname(mod.__file__), "data", "bin", "clang-format")
        except Exception:  # noqa: BLE001
            return ""

    cand = os.path.expanduser("~/.local/bin/clang-format")
    for c in (cand, shutil.which("clang-format") or "", _wheel_bin()):
        if _match(c):
            return c
    try:  # идемпотентно: wheel pin == rev CI
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--user", "--quiet", f"clang-format=={ver}"],
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as e:
        if log:
            log.warn(f"clang-format=={ver} install: {e}")
    for c in (cand, _wheel_bin()):
        if _match(c):
            return c
    return ""


def _lint_fix(ctx, mr) -> list[str]:
    """Под repo_lock, как остальные шаги (ревью кода, M8): worktree add и fetch в базовом клоне .orc/<репа>
    вне лока гонялись с checkout/clean соседних джоб за index.lock и ref-lock."""
    from ..taskctx import lockdir
    from ...services.repo import repo_lock

    with repo_lock(lockdir(ctx), mr["project"]):
        return _lint_fix_locked(ctx, mr)


def _lint_fix_locked(ctx, mr) -> list[str]:
    """Детерминированный clang-format по изменённым C++ файлам MR (БЕЗ LLM), в одноразовом worktree.
    Версия clang-format пинится из .pre-commit-config.yaml (= CI) и гоняется НАПРЯМУЮ — venv-машинерия
    pre-commit на хосте хрупкая (манифест/venv), а голый clang-format из PATH mismatch'ит версию CI.
    """
    git = ctx.services.git
    branch = mr.get("branch", "")
    changed = [f for f in ctx.services.gitlab.changed_files(mr["id"]) if f.endswith(_CXX)]
    if not changed:
        raise SkipItem(f"{mr['id']}: нет C++ файлов для форматирования")
    wt = (
        git.worktree_at_branch(
            mr["project"],
            branch,
            mr.get("target", "master"),
            name=f"lint-{mr['id'].split('!')[-1]}",
        )
        if git
        else None
    )
    if not wt:
        raise SkipItem(f"{mr['id']}: нет worktree для lint-фикса")
    with git.temporary(wt):
        ver = _pinned_cf_version(wt.path)
        if not ver:
            raise SkipItem(
                f"{mr['id']}: нет пина clang-format в .pre-commit-config.yaml (версия ≠CI), к человеку"
            )
        cf = _clang_format_bin(ver, ctx.log)
        if not cf:
            raise SkipItem(
                f"{mr['id']}: не удалось получить clang-format=={ver} (версия ≠CI), к человеку"
            )
        present = [
            f for f in changed if os.path.isfile(os.path.join(wt.path, f))
        ]  # changed_files видит и удалённые
        if not present:
            raise SkipItem(f"{mr['id']}: изменённых C++ файлов нет на диске (все удалены?)")
        r = subprocess.run(
            [cf, "-i", *present], cwd=wt.path, capture_output=True, text=True, timeout=600
        )
        if r.returncode != 0:
            raise SkipItem(f"{mr['id']}: clang-format упал ({r.stderr.strip()[:120]}), к человеку")
        files = work.commit(ctx, wt, "style: apply clang-format")
        if not files:
            raise SkipItem(
                f"{mr['id']}: clang-format v{ver} ничего не изменил (линт не воспроизвёлся)"
            )
        res = work.push(ctx, mr, wt, "push lint fix", ref=f"{mr['id']} ({branch})")
        pushed = res is not None
        if res is False:
            raise SkipItem(f"{mr['id']}: push lint-фикса упал")
        ctx.ledger.audit(
            "fix_pipeline.lint_fix",
            mr["id"],
            "ok" if pushed else "dry",
            ",".join(files)[:80],
            run_id=ctx.run_id,
        )
        return files


def _to_play(ctx, mr) -> list[dict]:
    """Ручные джобы MR, которые нажимаем сами (`fix_pipeline.play_manual`: проект/glob → имена
    джоб; `*` — все проекты): adcu_soc_sw — сборка, пакеты — cpp_publish (экспериментальный
    conan-пакет `@atom/mr-<iid>`). Только ставшие активными (status=manual) и один раз на head."""
    rules = ctx.settings.get("fix_pipeline.play_manual", {}) or {}
    names = {n for pat, ns in rules.items() if fnmatch.fnmatch(mr["project"], pat) for n in ns or []}
    gl = ctx.services.gitlab
    if not names or not getattr(gl, "manual_jobs", None):
        return []
    sha = mr.get("sha", "")[:12]
    return [j for j in gl.manual_jobs(mr["id"])
            if j["name"] in names and not ctx.ledger.done("fp_play", f"{mr['id']}@{sha}:{j['name']}")]


def _play_manual(ctx, mr, jobs) -> list[str]:
    gl, sha = ctx.services.gitlab, mr.get("sha", "")[:12]
    played = []
    for j in jobs:
        if ctx.acting(f"play manual job «{j['name']}»", mr["id"]):
            gl.play_job(mr["id"], j["id"])
            ctx.ledger.mark("fp_play", f"{mr['id']}@{sha}:{j['name']}")
        ctx.ledger.audit("fix_pipeline.play", mr["id"], "dry" if ctx.dry_run else "ok", j["name"],
                         run_id=ctx.run_id)
        played.append(j["name"])
    return played


def _rebase_needed(ctx, gl, mr) -> str:
    """Отстал от target — ребейзим не всегда: каждый ребейз — новый CI и сборка (~25 мин). Нужен, если
    конфликт, CI красный, GitLab требует ребейз для мержа (need_rebase) или fix_pipeline.rebase=always.
    → причина или ''."""
    if not gl.is_behind(mr["id"]):
        return ""
    if ctx.settings.get("fix_pipeline.rebase", "needed") == "always":
        return "отстал"
    if mr.get("has_conflicts"):
        return "конфликт с target"
    if mr.get("merge_status") == "need_rebase":
        return "GitLab требует ребейз для мержа"
    if gl.ci(mr["id"])["status"] == "failed":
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
    with repo_lock(lockdir(ctx), mr["project"]):
        done, note = _rebase(ctx, mr)
    if not done and note.startswith(_TRIED):
        # пару head уже пробовали (итог — к человеку раньше): не пишем в журнал/канал каждые 20 мин
        # (14–15.11: 78 записей «уже пробовали N мин назад» по !2841 и !254) — пропуск до нового push
        raise SkipItem(f"{mr['id']}: {note}")
    ctx.ledger.audit("fix_pipeline.rebase", mr["id"],
                     "ok" if done and not ctx.dry_run else ("dry" if done else "human"), note[:80], run_id=ctx.run_id)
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
    return gl.ci(mr["id"])["status"] != "failed" and _to_play(ctx, mr)


def _do_play(ctx, gl, mr, jobs):
    """CI не красный, активна ручная джоба из play_manual (сборка adcu, cpp_publish) — нажать."""
    names = _play_manual(ctx, mr, jobs)
    _note(ctx, mr, "play", f"{mr['id']}: {', '.join(names)}")
    ctx.report(mr, "нажал " + ", ".join(f"«{n}»" for n in names))
    return _done(mr, "play")


def _need_retry(ctx, gl, mr):
    """Упавшая джоба из `fix_pipeline.retry_jobs` (проект/glob → шаблоны имён по порядку): HIL-прогоны
    на стенде (adcu `auto_tests::neo-*`) падают по состоянию стенда, а не кода — их достаточно
    перезапустить. Порядок шаблонов — порядок перезапуска: пока раньшая джоба списка идёт или ждёт,
    позднюю (гейт по её результату, `test-status::*`) не трогаем. Не больше `max_job_retries` на
    (head, имя джобы)."""
    rules = ctx.settings.get("fix_pipeline.retry_jobs", {}) or {}
    pats = [p for proj, ps in rules.items() if fnmatch.fnmatch(mr["project"], proj) for p in ps or []]
    if not pats or not getattr(gl, "jobs", None):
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
    sha = mr.get("sha", "")[:12]
    key = f"fp_retry.{mr['id']}@{sha}:{job['name']}"
    tries = int(ctx.ledger.get_state(key, "0") or 0) + 1
    if ctx.acting(f"retry job «{job['name']}» ({tries})", mr["id"]):
        gl.retry_job(mr["id"], job["id"])
        ctx.ledger.set_state(key, str(tries))
    ctx.ledger.audit("fix_pipeline.retry_job", mr["id"], "dry" if ctx.dry_run else "ok", job["name"], run_id=ctx.run_id)
    ctx.report(mr, f"перезапустил «{job['name']}» (попытка {tries})")
    return _done(mr, "retry_job")


def _need_ci(ctx, gl, mr):
    ci = gl.ci(mr["id"])
    return ci if ci["status"] == "failed" else None


def _do_ci(ctx, gl, mr, ci):
    """Красный CI: упал lock-check → нажать lock-update; инфра → retry; lint → clang-format;
    код → кодер в сессии задачи."""
    lock_failed = [f for f in ci.get("failed") or []
                   if fnmatch.fnmatch(f, ctx.settings.get("fix_pipeline.lock_check_job", "*lock-check*"))]
    if lock_failed:
        return _lock_update(ctx, gl, mr, lock_failed)
    if ci.get("kind") == "infra":
        rt = ctx.acting("retry pipeline", mr["id"])
        if rt:
            gl.retry_pipeline(mr["id"])
        ctx.report(mr, f"перезапустил пайплайн (инфра: {', '.join(ci.get('failed') or [])[:120]})")
        ctx.ledger.audit("fix_pipeline.retry", mr["id"], "ok" if rt else "dry", "infra flake", run_id=ctx.run_id)
        return _done(mr, "retry")
    # Дедуп по head-sha на cooldown (fix_pipeline.retry_after, 4ч): проваленная попытка (кодер, туннель,
    # сборка) не сжигает head навсегда, но и не зацикливает пуши. Метка ДО попытки (live).
    tag = f"{mr['id']}@{mr.get('sha', '')}"
    if not ctx.dry_run:
        age = ctx.ledger.age("fp_push", tag)
        if age is not None and age < ctx.settings.get("fix_pipeline.retry_after", 4 * 3600):
            raise SkipItem(f"{mr['id']}: этот head уже пробовали фиксить {int(age // 60)} мин назад — жду новый push")
        ctx.ledger.mark("fp_push", tag)
    if ci.get("kind") == "lint":
        changed = _lint_fix(ctx, mr)
        _note(ctx, mr, "lint-fix", f"{mr['id']}: {', '.join(changed)}" if changed else mr["id"])
        ctx.report(mr, f"lint-fix (clang-format): {len(changed)} файл(ов), push")
        return _done(mr, "lint-fix", pushed=not ctx.dry_run, files=changed)
    with repo_lock(lockdir(ctx), mr["project"]):  # код → кодер; конфликт с target не блокирует
        return _code_fix(ctx, mr, [])


def _lock_update(ctx, gl, mr, lock_failed):
    """Упала проверка lockfile → нажать ручную lock-update: CI перегенерирует lock и закоммитит
    (CI Robot), новый пайплайн. Раз на head MR; кнопки нет — к человеку."""
    tag = f"{mr['id']}@{mr.get('sha', '')[:12]}"
    if ctx.ledger.done("fp_lockupd", tag):
        raise SkipItem(f"{mr['id']}: {', '.join(lock_failed)} упал, lock-update на этом head уже нажимал — жду")
    pat = ctx.settings.get("fix_pipeline.lock_update_job", "*lock-update*")
    upd = [j for j in (gl.manual_jobs(mr["id"]) if getattr(gl, "manual_jobs", None) else [])
           if fnmatch.fnmatch(j["name"], pat)]
    if not upd:
        _human(ctx, mr, f"{', '.join(lock_failed)} упал, а ручной джобы обновления lock нет")
    if ctx.acting(f"play manual job «{upd[0]['name']}»", mr["id"]):
        gl.play_job(mr["id"], upd[0]["id"])
        ctx.ledger.mark("fp_lockupd", tag)
    _note(ctx, mr, "lock-update", f"{mr['id']}: {', '.join(lock_failed)} → {upd[0]['name']}")
    ctx.report(mr, f"{', '.join(lock_failed)} упал — нажал «{upd[0]['name']}» (CI перегенерирует lock)")
    return _done(mr, "lock-update")


STEPS = (
    ("rebase", _rebase_needed, _do_rebase),
    ("bump", lambda ctx, gl, mr: BD.plan(ctx, mr), _do_bump),
    ("play", _need_play, _do_play),
    ("retry_job", _need_retry, _do_retry),
    ("ci", _need_ci, _do_ci),
)


@registry.agent("fix_pipeline.select")
def select_mrs(ctx, _params):
    gl = ctx.services.gitlab
    projects = ctx.settings.get("review.projects", [])
    targeted = bool(getattr(gl, "targets", None))  # явный --mr: чиним и чужой MR (не требуем авторства)
    cands = [m for m in gl.open_mrs(projects or None)
             if (targeted or m.get("mine")) and any(need(ctx, gl, m) for _, need, _ in STEPS)]
    ctx.log.info(f"MR к доводке: {len(cands)}")
    return cands


@registry.agent("fix_pipeline.one_mr")
def fix_pipeline_one(ctx, mr):
    """Первый нужный шаг из STEPS; после него ход по MR закончен (CI перезапустится на новом head)."""
    gl = ctx.services.gitlab
    # пустой MR (ветка совпала с target): ребейзить и чинить нечего — пуш только гонял бы CI
    if getattr(gl, "is_empty", None) and gl.is_empty(mr["id"]):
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


def _rebase(ctx, mr) -> tuple[bool, str]:
    """→ (сделан, что). Без конфликтов — GitLab API; конфликт — локально с lockfile-слиянием и
    push --force-with-lease на fetched-sha (чужой пуш не затираем). dry — локально и откат."""
    gl, git = ctx.services.gitlab, ctx.services.git
    target = mr.get("target") or gl.default_branch(mr["project"])
    if not mr.get("has_conflicts"):
        if not ctx.acting("rebase (GitLab API)", mr["id"]):
            return True, f"серверный rebase на {target}"
        err = gl.rebase(mr["id"])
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
        if note.startswith("конфликт не в lockfile") and ctx.settings.get(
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
    git = ctx.services.git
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
    """Сама попытка слияния (см. _merge_resolve)."""
    git = ctx.services.git
    eng = engine(ctx, "fix_pipeline")
    key = session_key(mr)
    # сессию — ДО merge: ход восстановления контекста должен видеть чистый чекаут
    sid, prefix = open_task_session(ctx, key, parent_ticket(mr), mr, "merge-ctx", eng=eng)
    base = git._git(wt.path, "merge-base", "HEAD", tsha).stdout.strip()
    ok, files, deleted, locks, note = git.merge_start(wt, tsha)
    if not ok:
        return False, note
    regen = bool(locks) and os.path.isfile(
        os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "config", "lock",
                     mr["project"].replace("/", "__") + ".sh")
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
                lines += [f"- {rd}/{f} — НЕ трогай: оркестратор перегенерирует его после твоих правок "
                          "(как lock-джоба CI)" for f in locks]
            runbook, sent = prompts.runbooks_once(ctx, sid, [
                ctx.services.usecase_runbooks.item("fix_pipeline"), ctx.services.runbooks.item(mr["project"])])
            msg = prompts.render(
                "fix_pipeline.merge",
                tools=prompts.tools_note(resumed(eng, sid)),
                context=prefix,
                runbook=runbook,
                mr=mr["id"],
                target=target,
                base=base[:12],
                tsha=tsha[:12],
                files="\n".join(lines),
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
        if not build_configured(ctx.settings, mr["project"]):  # не «красная»: проверить нечем
            return False, f"нет verify для {mr['project']} (config/verify) — не пушу; итог — {preview}"
        if not build_ok(ctx.settings, mr["project"], wt.path, ctx.log, require=True):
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
    final, sid = coder_turn(ctx, (prefix or "") + msg, key=key, sid=sid, repo_path=wt.path, tag="merge-fix",
                            eng=eng)
    cause = next((ln.split(":", 1)[1].strip() for ln in reversed((final or "").splitlines())
                  if ln.strip().lower().startswith("cause:")), "")
    if touched_locks(wt.path):
        return False, "кодер правил lock-файл", sid
    files = work.commit(ctx, wt, f"fix: после слияния {target} — {cause or 'контракт из ' + target}")
    if not files:
        return False, "кодер не дал правок", sid
    precommit_fix(wt.path, files, ctx.log, amend=True)
    if not build_ok(ctx.settings, mr["project"], wt.path, ctx.log, require=True):
        return False, "правка кодера не помогла", sid
    ctx.log.info(f"{mr['id']}: после слияния {target} — починил ({len(files)} файл(ов)): {cause[:160]}")
    return True, cause or f"{len(files)} файл(ов)", sid


def _code_fix(ctx, mr, actions):
    gl, git = ctx.services.gitlab, ctx.services.git
    wt = git.prepared_checkout(mr["project"], mr.get("branch", "")) if git else None
    if not wt:
        raise SkipItem(f"{mr['id']}: не удалось подготовить чекаут для фикса")
    raw = gl.trace(mr["id"]) or ""
    # цельный трейс не влазит в окно — отфильтрованные строки ошибок.
    trace = trace_errors(raw) if raw else "(трейс пуст)"
    key = session_key(mr)  # свой MR → сессия задачи; чужой (--mr) → своя по MR
    eng = engine(ctx, "fix_pipeline")
    sid, prefix = open_task_session(ctx, key, parent_ticket(mr), mr, "pipeline-ctx", eng=eng)
    runbook, sent = prompts.runbooks_once(ctx, sid, [
        ctx.services.usecase_runbooks.item("fix_pipeline"), ctx.services.runbooks.item(mr["project"])])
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
        _human(ctx, mr, f"кодер правил lock-файл ({', '.join(locks)}) — не пушу; lock перегенерирует скрипт/conan-lock-update")
    files = work.commit(ctx, wt, _fix_msg(diagnosis))  # opencode не коммитит — коммитим сами
    if not files:
        ctx.log.warn(f"{mr['id']}: кодер не дал правок — {final[:160]}")
        _human(ctx, mr, "CI красный, кодер не дал правок")
    precommit_fix(wt.path, files, ctx.log, amend=True)  # стиль репы, не блокирует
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


@registry.agent("fix_pipeline.report")
def report(ctx, results):
    results = [r for r in results if r]
    acts = [a for r in results for a in r["actions"]]
    diag = sum(r["diagnose_steps"] for r in results)
    ctx.log.info(
        f"fix-pipeline готово: MR={len(results)} " f"actions={acts} diagnose_tool_calls={diag}"
    )
    return {"mrs": len(results), "actions": acts, "diagnose_steps": diag, "details": results}


fix_pipeline = registry.pipeline(
    "fix_pipeline",
    [
        Produce(lambda ctx: None),
        select_mrs,
        Limit(lambda ctx: ctx.settings.get("review.max_mrs_per_run", 3)),
        ForEach(fix_pipeline_one, on_error="collect"),
        report,
    ],
)
