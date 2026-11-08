"""ensure_repo — рабочее дерево на ветке MR для пишущих джоб (fix-comments/fix-pipeline).

Две стратегии, одна точка входа:
  • persistent-чекаут из settings.checkouts — fetch+checkout ветки MR в нём (тёплый,
    с build-кешем; для больших ADAS-репо);
  • clone-on-demand для репо без чекаута — shallow `git clone --depth 1 --branch <ветка>`
    (без истории) + `submodule update --depth 1 --recursive` (если сборке нужны сабмодули).

Всегда возвращает дерево, ВЫВЕРЕННОЕ на ветке MR (дефолтные ветки у нас не
стандартизированы — navigation=dev, adcu/lmb=master — и могут устареть). None — если
не удалось. Clone-кеш держит PAT в origin-URL, поэтому лежит под chmod 700.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
from contextlib import contextmanager

_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}  # не висеть на запросе кредов (headless)


def _run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, env=_ENV)


def _set_identity(wt: str) -> None:
    """Локальная git-identity, чтобы коммиты кодера были от пользователя, а не 'Your Name'."""
    _run(["git", "-C", wt, "config", "user.name", "Anatoly Kabakov"])
    _run(["git", "-C", wt, "config", "user.email", "anatoly.kabakov@mail.ru"])


def build_ok(settings, project: str, wt: str, log=None, require: bool = False) -> bool:
    """Build-gate (сборка+тесты) перед пушем — команда из settings.builds.<project>.

    require=True (как orcestra autofix.verify): нет команды → НЕ verified → False,
    пуш невозможен, пока не сказано, как собирать. require=False — мягкий (fix_pipeline).
    """
    # verify-скрипт на репо (config/verify/<slug>.sh) — приоритет; иначе settings.builds
    vdir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config", "verify")
    slug = project.replace("/", "__")
    script = os.path.join(vdir, slug + ".sh")  # verify-скрипт НА ЭТОТ репо (opt-in)
    builds = settings.get("builds") or {}
    if os.path.isfile(script):
        cmd = f"bash {script}"
    else:
        cmd = builds.get(project) if isinstance(builds, dict) else None
    if not cmd:
        if log:
            log.info(
                f"build-gate не настроен для {project}"
                + (" — НЕ пушу (verify обязателен)" if require else " — пуш без сборки")
            )
        return not require
    if log:
        log.info(f"build-gate {project}: сборка…")
    r = subprocess.run(cmd, shell=True, cwd=wt, capture_output=True, text=True)
    if r.returncode != 0 and log:
        log.info(f"build-gate {project}: КРАСНЫЙ — {(r.stderr or r.stdout)[-200:].strip()}")
    return r.returncode == 0


def precommit_fix(wt: str, files: list[str] | None = None, log=None, amend: bool = False) -> None:
    """Автоправка стиля перед пушем: хуки pre-commit САМОЙ репы (.pre-commit-config.yaml) по
    изменённым файлам — как линт в CI, но по нашей правке. Форматтеры (clang-format, black…) правят
    файлы сами (второй прогон проверяет). Лучшее усилие: красный хук, нет pre-commit, таймаут —
    только в лог, агента не валит и пуш не блокирует.

    files=None — незакоммиченные изменения; amend=True — правка уже закоммичена, исправления
    хуков дописываются в тот же коммит. pre-commit прячет незастейдженное в stash и проверяет
    индекс — поэтому git add перед прогоном.
    """
    if not os.path.isfile(os.path.join(wt, ".pre-commit-config.yaml")):
        return
    exe = shutil.which("pre-commit")
    if not exe:
        if log:
            log.info("precommit: pre-commit не найден — стиль не правлю")
        return

    def git(*a):
        return subprocess.run(["git", "-C", wt, *a], capture_output=True, text=True).stdout

    if files is None:
        files = [ln[3:].split(" -> ")[-1] for ln in git("status", "--porcelain").splitlines()]
    files = [f for f in files if os.path.isfile(os.path.join(wt, f))]
    if not files:
        return
    try:
        for _ in range(2):
            git("add", "-A")
            r = subprocess.run(
                [exe, "run", "--files", *files], cwd=wt, capture_output=True, text=True, timeout=900
            )
            if r.returncode == 0:
                break
        else:
            if log:
                bad = [ln for ln in (r.stdout or "").splitlines() if "Failed" in ln]
                log.info(f"precommit: остался красным (не блокирует) — {'; '.join(bad)[:300]}")
    except (OSError, subprocess.SubprocessError) as e:
        if log:
            log.info(f"precommit: не отработал (не блокирует) — {type(e).__name__}: {e}"[:300])
    if amend and git("status", "--porcelain").strip():
        git("add", "-A")
        git("commit", "-q", "--amend", "--no-edit", "--no-verify")


def git_authurl(gitlab, project: str) -> str | None:
    """HTTPS+PAT-remote для git-операций из контейнера. origin постоянных чекаутов — SSH
    (`git@gitlab.int`), а контейнер SSH не умеет (nc/ключей нет); fetch/rebase/push через
    origin падали молча. Отдаём эфемерный URL (PAT в конфиг чекаута НЕ пишем)."""
    if hasattr(gitlab, "host") and hasattr(gitlab, "token"):
        return f"https://oauth2:{gitlab.token()}@{gitlab.host()}/{project}.git"
    return None


def rebase_onto(wt: str, target: str, log=None, remote: str | None = None) -> bool:
    """Ребейз ветки на свежий <target> — проверяем код «как вольётся» (orcestra).

    remote — HTTPS+PAT URL (см. git_authurl); None → origin (офлайн/совместимость).
    Конфликт → abort (НЕ авторазрул). True = ребейз чист или не нужен.
    """
    if not wt or not target:
        return True
    src = remote or "origin"
    _run(["git", "-C", wt, "fetch", src, target])
    ref = "FETCH_HEAD" if remote else f"origin/{target}"
    r = _run(["git", "-C", wt, "rebase", ref])
    if r.returncode != 0:
        _run(["git", "-C", wt, "rebase", "--abort"])
        if log:
            log.info(f"rebase на {target} конфликтует — abort, ветку не трогаю")
        return False
    return True


def push_branch(wt: str, branch: str, log=None, remote: str | None = None) -> bool:
    """Реальный git push ветки MR из рабочего дерева. True только при успехе.

    remote — HTTPS+PAT URL (origin чекаута — SSH, из контейнера не пушится). Без пуша
    fix-comments/fix-pipeline резолвили треды, не запушив правку (ложное «адресовано»).
    """
    if not wt or not branch:
        return False
    r = _run(["git", "-C", wt, "push", remote or "origin", f"HEAD:{branch}"])
    if r.returncode != 0 and log:
        log.info(f"push {branch} упал: {(r.stderr or r.stdout)[:160]}")
    return r.returncode == 0


def checkout_path(settings, project: str) -> str:
    """Где лежит чекаут репы (без git-операций): постоянный из `checkouts` или клон в clone_cache."""
    base = (settings.get("checkouts", {}) or {}).get(project)
    if base:
        return os.path.realpath(os.path.expanduser(base))
    cache = os.path.realpath(os.path.expanduser(settings.get("clone_cache", "~/.cache/orc_clones")))
    return os.path.join(cache, project.replace("/", "__"))


def _dirty_elsewhere(dest: str, branch: str) -> str:
    """Незакоммиченные правки в отслеживаемых файлах на ДРУГОЙ ветке → её имя, иначе ''.
    Общий workspace (~/atom): это чужая (ручная) работа — не сносим её `checkout -- .`."""
    cur = _run(["git", "-C", dest, "rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    if cur == branch:
        return ""
    dirty = _run(["git", "-C", dest, "status", "--porcelain", "--untracked-files=no"]).stdout
    return cur if dirty.strip() else ""


def ensure_repo(settings, gitlab, project: str, branch: str, log=None) -> str | None:
    # live = боевой GitlabLive (есть host/token для clone); fake = офлайн-тест (git не трогаем)
    live = hasattr(gitlab, "host") and hasattr(gitlab, "token")
    base = (settings.get("checkouts", {}) or {}).get(project)
    if base:
        dest = os.path.realpath(os.path.expanduser(base))
        if live and branch and os.path.isdir(os.path.join(dest, ".git")):
            other = _dirty_elsewhere(dest, branch)
            if other:
                if log:
                    log.warn(
                        f"{project}: незакоммиченные правки на ветке {other} — не переключаю "
                        f"на {branch} и не сношу (общий workspace, к человеку)"
                    )
                return None
            # чистый чекаут без re-clone: сносим правки рабочего дерева и build, затем
            # переключаемся на ветку MR в состоянии origin (локальное состояние затирается)
            # чистый чекаут без re-clone (ДО кодера): сносим правки рабочего дерева и build,
            # фетчим и переключаемся на ветку MR в состоянии origin (локальное затирается)
            _run(["git", "-C", dest, "checkout", "--", "."])
            _run(["rm", "-rf", os.path.join(dest, "build")])
            # фетчим по HTTPS+PAT, НЕ через origin: у постоянных чекаутов origin обычно SSH
            # (git@…), а из сборочного контейнера SSH недоступен (nc/ключей нет) → fetch падал
            # молча и ensure_repo возвращал None («нет рабочего дерева»). HTTPS+PAT доходит.
            authurl = f"https://oauth2:{gitlab.token()}@{gitlab.host()}/{project}.git"
            if _run(["git", "-C", dest, "fetch", authurl, branch]).returncode != 0:
                return None
            if _run(["git", "-C", dest, "checkout", "-B", branch, "FETCH_HEAD"]).returncode != 0:
                return None
            _set_identity(dest)
            _submodules(dest)
        return dest  # фейк/не-git — отдаём путь из checkouts как есть
    if not live:
        return f"/worktree/{project}"  # офлайн-фейк: символ. путь (фейк-кодер); lint отсеет сам
    if not branch:
        return None

    # clone-on-demand (depth 1) — боевой репо без постоянного чекаута
    host, pat = gitlab.host(), gitlab.token()
    dest = checkout_path(settings, project)
    os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
    authurl = f"https://oauth2:{pat}@{host}/{project}.git"
    if os.path.isdir(os.path.join(dest, ".git")):
        other = _dirty_elsewhere(dest, branch)
        if other:
            if log:
                log.warn(f"{project}: незакоммиченные правки на ветке {other} — не переключаю")
            return None
        if _run(["git", "-C", dest, "fetch", "--depth", "1", "origin", branch]).returncode != 0:
            return None
        _run(["git", "-C", dest, "checkout", "-B", branch, "FETCH_HEAD"])
    else:
        r = _run(
            ["git", "clone", "--depth", "1", "--branch", branch, "--single-branch", authurl, dest]
        )
        if r.returncode != 0:
            if log:
                log.info(
                    f"clone {project}@{branch} упал: "
                    f"{(r.stderr or '').replace(pat, '***')[:160]}"
                )
            return None
        # сабмодули по любому URL-стилю получат PAT через insteadOf (PAT уже в origin)
        for rw in (f"https://{host}/", f"git@{host}:", f"ssh://git@{host}/"):
            _run(
                [
                    "git",
                    "-C",
                    dest,
                    "config",
                    "--add",
                    f"url.https://oauth2:{pat}@{host}/.insteadOf",
                    rw,
                ]
            )
    _set_identity(dest)
    _submodules(dest)
    return dest


def fresh_worktree(
    settings, gitlab, project: str, base: str, new_branch: str, log=None
) -> str | None:
    """Клон target-репо на дефолтной ветке + НОВАЯ ветка — для кросс-репо правки (task.work)."""
    live = hasattr(gitlab, "host") and hasattr(gitlab, "token")
    if not live:
        return None  # офлайн-фейк кросс-репо MR не делает
    wt = ensure_repo(settings, gitlab, project, base, log)  # клон/чекаут базовой ветки
    if not wt:
        return None
    if _run(["git", "-C", wt, "checkout", "-B", new_branch]).returncode != 0:
        return None
    return wt


def _submodules(dest: str) -> None:
    if os.path.exists(os.path.join(dest, ".gitmodules")):
        _run(["git", "-C", dest, "submodule", "update", "--init", "--recursive", "--depth", "1"])


@contextmanager
def repo_lock(lock_dir: str, project: str):
    """Блокирующий flock на репу: checkout→commit→push одной репы не пересекаются между процессами
    (демон и ручной `orc run` в общем workspace ~/atom). Ждёт, а не пропускает — работа по задаче
    не теряется из-за соседа. Kernel сбрасывает лок при краше процесса."""
    os.makedirs(lock_dir, exist_ok=True)
    f = open(os.path.join(lock_dir, f"repo-{project.replace('/', '__')}.lock"), "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()
