"""verify-гейт сборки перед push: команда verify репы, build_ok, причина красной (логи, инфраструктура),
lock-файл (lock_update, touched_locks), стиль (precommit_fix), land_check."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
from orchestrator import paths
from orchestrator.core.services.vcs.run import _bounded, _run, _safe, git, run_git
from orchestrator.core.services.vcs.worktree import discard, stage_all


def lock_update(project: str, wt: str, log=None) -> bool | None:
    """Перегенерировать lockfile репы скриптом config/lock/<slug>.sh (как lock-джоба CI).
    None — скрипта для репы нет; True/False — получилось или нет."""
    root = paths.ROOT
    script = os.path.join(root, "config", "lock", project.replace("/", "__") + ".sh")
    if not os.path.isfile(script):
        return None
    if log:
        log.info(f"lock-update {project}: перегенерация lockfile…")
    r = _bounded(["bash", script], timeout=int(os.environ.get("ORC_LOCK_TIMEOUT_S", "3600")), cwd=wt)
    if r is None:
        if log:
            log.info(f"lock-update {project}: таймаут — прерван")
        return False
    if r.returncode != 0 and log:
        log.info(f"lock-update {project}: упал — {(r.stderr or r.stdout)[-300:].strip()}")
    return r.returncode == 0


_VERIFY_DIR = os.path.join(paths.ROOT, "config", "verify")
# собранные демоном из .gitlab-ci.yml (agents/shared/verify) — после ручных config/verify
GEN_VERIFY_DIR = os.path.join(paths.ROOT, "var", "verify")


def verify_slug(project: str) -> str:
    return project.replace("/", "__") + ".sh"


def _conan_with_tests(wt: str) -> bool:
    """Рецепт conan с опцией build_testing (conan/conanfile.py или в корне) — то, что умеет общий _conan.sh."""
    for rel in ("conan/conanfile.py", "conanfile.py"):
        try:
            with open(os.path.join(wt, rel), encoding="utf-8", errors="replace") as f:
                if "build_testing" in f.read():
                    return True
        except OSError:
            pass
    return False


def verify_cmd(settings, project: str, wt: str = "") -> tuple[str | None, str]:
    """Команда build-gate → (команда | None, откуда): config/verify/<slug>.sh (свой на репо) → settings.builds →
    по умолчанию _conan.sh для conan-рецепта с build_testing. ADAS-55566: новая репа rc — обычный conan-пакет,
    но без своего скрипта демон не пушил («нет verify»). Без тестов _conan.sh красный (CTestTestfile не найден),
    так что дефолт не даёт ложного зелёного."""
    script = os.path.join(_VERIFY_DIR, verify_slug(project))
    if os.path.isfile(script):
        return f"bash {script}", "config/verify"
    gen = os.path.join(GEN_VERIFY_DIR, verify_slug(project))
    if os.path.isfile(gen):  # хелперы (_ctest.sh, _conan.sh) — из config/verify: ORC_VERIFY
        return f"ORC_VERIFY={_VERIFY_DIR} bash {gen}", "var/verify (из .gitlab-ci.yml)"
    builds = (settings.get("builds") if settings is not None else None) or {}
    if isinstance(builds, dict) and builds.get(project):
        return builds[project], "settings.builds"
    if wt and _conan_with_tests(wt):
        return f"bash {os.path.join(_VERIFY_DIR, '_conan.sh')}", "по умолчанию (conan)"
    return None, ""


def build_ok(settings, project: str, wt: str, log=None, require: bool = False, test_filter: str = "") -> bool:
    """Build-gate (сборка+тесты) перед пушем — команда verify_cmd.

    require=True: нет команды → НЕ verified → False,
    пуш невозможен, пока не сказано, как собирать. require=False — мягкий (fix_pipeline).
    test_filter — только для build_check модели: регэксп имён тестов (ORC_TEST_FILTER → ctest -R), корпус LMB не
    гоняется. Гейт перед push его не передаёт.
    """
    cmd, origin = verify_cmd(settings, project, wt)
    if not cmd:
        if log:
            log.info(
                f"build-gate не настроен для {project}"
                + (" — НЕ пушу (verify обязателен)" if require else " — пуш без сборки")
            )
        return not require
    if log:
        log.info(
            f"build-gate {project}: сборка…"
            + (f" (verify {origin})" if origin.startswith("по умолч") else "")
            + (f" (тесты по фильтру {test_filter!r})" if test_filter else "")
        )
    limit = int(settings.get("build_timeout_s") or 7200)
    retries = int(settings.get("build_infra_retries") or 2)
    pause = float(settings.get("build_infra_pause_s") or 60)
    from orchestrator.core.services.vcs.heavy import slot

    _LAST_INFRA.pop(project, None)
    _LAST_LOG.pop(project, None)  # причина красной — только из ЭТОЙ сборки (26.11: таймаут брал вчерашний лог)
    _LAST_TIMEOUT.pop(project, None)
    for attempt in range(retries + 1):
        # причина — только последней попытки (ревью 28.11: попытка 0 упала на conan, попытка 1 — на компиляции, а флаг
        # «инфраструктура» оставался, land_check отвечал INFRA_PREFIX — правку откатывали как «сеть», не чинили)
        _LAST_INFRA.pop(project, None)
        with slot(f"verify {project}", log):  # одна тяжёлая работа на машину (core/services/vcs/heavy.py)
            env = _safe(ORC_TEST_FILTER=test_filter) if test_filter else None
            r = _bounded(cmd, timeout=limit, shell=True, cwd=wt, env=env)
        if r is None:
            if log:
                log.info(f"build-gate {project}: таймаут {limit} с — сборка прервана, считаю красной")
            _LAST_TIMEOUT[project] = limit
            return False
        if r.returncode == 0:
            _save_build_log(project, r)  # итог корпуса LMB (A/B, гейты) печатается и в зелёной — build_check покажет
            if log:  # 26.11: зелёный не писался — ревью сессий видело «сборка…» без итога и решало «гейта не было»
                log.info(f"build-gate {project}: зелёный")
            return True
        dest = _save_build_log(project, r)
        if log:
            # причина — red_reason по всему выводу: хвост stdout на 200 знаков давал «КРАСНЫЙ — _format_check», хотя
            # упал тест (01.12 ADAS-55754: цель parking_node_format_check просто стояла последней строкой)
            out = (r.stdout or "") + "\n" + (r.stderr or "")
            log.info(
                f"build-gate {project}: КРАСНЫЙ — {red_reason(out) or (r.stderr or r.stdout)[-200:].strip()}"
                + (f" (полный лог: {dest})" if dest else "")
            )
        # 25.11 (ревью сессий ADAS-52774): conan-remote/SSL упал до компиляции — это не правка модели; повтор
        # сборки самим оркестратором, к модели «сборка красная» не идёт, правку не откатываем ради починки
        hit = infra_failure((r.stdout or "") + "\n" + (r.stderr or ""))
        if not hit:
            return False
        _LAST_INFRA[project] = hit
        if attempt < retries:
            if log:
                log.info(f"build-gate {project}: сбой инфраструктуры ({hit}) — повтор через {pause:g} с")
            import time

            time.sleep(pause)
    return False


# Сбой окружения сборки, а не кода: сеть, conan-remote, SSL, блокировка базы conan, pypi. Засчитывается только
# без ошибок компиляции и упавших тестов в том же логе (в логах тестов бывает свой «Connection refused»).
BUILD_INFRA = re.compile(
    r"remote '[^']+' (?:is )?not available|Unable to connect to (?:remote|\S+:\d+)|UNEXPECTED_EOF_WHILE_READING|"
    r"SSL(?:Error|: |\]).{0,60}(?:EOF|handshake|timed out)|Connection (?:refused|reset by peer|timed out)|"
    r"Could not resolve host|Temporary failure in name resolution|Read timed out|ReadTimeoutError|"
    r"failed to acquire database lock|HTTPSConnectionPool|(?:502 Bad Gateway|503 Service Unavailable)|"
    r"No matching distribution found|"
    # 05.12 tsr!82: conan без профиля и полный диск роняли гейт как «сборка красная» — правку откатывали,
    # задачу хоронили «к человеку», хотя чинится среда, не код
    r"default build profile .*doesn't exist|No space left on device",
    re.I,
)


INFRA_PREFIX = "сборка не прошла (инфраструктура)"


_LAST_INFRA: dict[str, str] = {}


_LAST_TIMEOUT: dict[str, int] = {}


def infra_failure(text: str) -> str:
    """Строка лога со сбоем окружения ('' — сбой в коде: ошибка компиляции / тесты / не распознан)."""
    if not text or red_reason(text).startswith(("упали тесты", "ошибка компиляции")):
        return ""
    m = BUILD_INFRA.search(text)
    if not m:
        return ""
    start = text.rfind("\n", 0, m.start()) + 1
    end = text.find("\n", m.end())
    return text[start : end if end >= 0 else len(text)].strip()[:200]


_LAST_LOG: dict[str, str] = {}


def red_excerpt(log: str, limit: int = 120) -> str:
    """Из лога красной сборки — то, что нужно кодеру: блоки упавших gtest ([ RUN ] … [  FAILED  ]), строки
    error:/Failure/Expected, итог CTest. Не весь лог (тысячи строк конфигурации conan)."""
    lines = log.splitlines()
    keep, block = [], False
    for ln in lines:
        if "[ RUN      ]" in ln:
            block, cur = True, [ln]
            continue
        if block:
            cur.append(ln)
            if "[       OK ]" in ln:
                block = False
            elif "[  FAILED  ]" in ln:
                keep += cur[-40:]
                block = False
            continue
        if re.search(r"error:|Failure|Expected|tests FAILED|\(Failed\)|\(Timeout\)|CMake Error", ln):
            keep.append(ln)
    out = list(dict.fromkeys(keep))
    return "\n".join(out[-limit:]) or "\n".join(lines[-40:])


def red_reason(text: str, limit: int = 3) -> str:
    """Что именно красное: упавшие тесты CTest («The following tests FAILED»), иначе первая ошибка
    компиляции. Хвост лога (200 символов) для этого не годится — 15.11 от «da_node_aw_test» в логе
    демона осталось «…ycle_test», и причину приписали другому тесту."""
    failed = re.findall(r"^\s*\d+ - (\S+) \((?:Failed|Timeout|SEGFAULT|Subprocess aborted|Not Run)", text, re.M)
    if failed:
        names = list(dict.fromkeys(failed))
        return "упали тесты: " + ", ".join(names[:limit]) + (f" (+{len(names) - limit})" if len(names) > limit else "")
    err = re.search(r"^(\S+?:\d+(?::\d+)?: (?:fatal )?error: .{0,160})", text, re.M)
    if err:
        return "ошибка компиляции: " + err.group(1)
    m = re.search(r"^(?:CMake Error|ERROR:).{0,160}", text, re.M)
    return m.group(0) if m else ""


def last_build_log(project: str) -> str:
    """Текст последнего лога сборки репы в этом процессе ('' — не было)."""
    path = _LAST_LOG.get(project, "")
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def last_build_log_path(project: str) -> str:
    """Путь к последнему логу сборки репы ('' — не было) — модели в ход починки: читает сама."""
    return _LAST_LOG.get(project, "")


def _save_build_log(project: str, r) -> str:
    """Полный вывод красной сборки → var/traces/build-<репо>-<время>.log (verify-скрипт свой лог удаляет)."""
    import time

    tdir = os.path.join(paths.ROOT, "var", "traces")
    try:
        os.makedirs(tdir, exist_ok=True)
        dest = os.path.join(tdir, f"build-{project.rsplit('/', 1)[-1]}-{time.strftime('%Y%m%d-%H%M%S')}.log")
        with open(dest, "w", encoding="utf-8") as f:
            f.write((r.stdout or "") + ("\n--- stderr ---\n" + r.stderr if r.stderr else ""))
        _LAST_LOG[project] = dest
        return dest
    except OSError:
        return ""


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
        return run_git(wt, *a).stdout

    if files is None:
        files = [ln[3:].split(" -> ")[-1] for ln in git("status", "--porcelain").splitlines()]
    files = [f for f in files if os.path.isfile(os.path.join(wt, f))]
    if not files:
        return
    try:
        for _ in range(2):
            stage_all(wt)
            # хуки репы — её код (и правки модели в .pre-commit-config.yaml): без паролей демона (ревью 28.11)
            r = subprocess.run(
                [exe, "run", "--files", *files], cwd=wt, capture_output=True, text=True, timeout=900, env=_safe()
            )
            if r.returncode == 0:
                break
        else:
            if log:
                bad = [ln for ln in (r.stdout or "").splitlines() if "Failed" in ln]
                tail = " | ".join(x.strip() for x in ((r.stderr or "") + (r.stdout or "")).strip().splitlines()[-3:])
                log.info(f"precommit: остался красным (не блокирует) — {'; '.join(bad) or tail}"[:400])
    except (OSError, subprocess.SubprocessError) as e:
        if log:
            log.info(f"precommit: не отработал (не блокирует) — {type(e).__name__}: {e}"[:300])
    if amend and git("status", "--porcelain").strip():
        stage_all(wt)
        git("commit", "-q", "--amend", "--no-edit", "--no-verify")


def touched_locks(wt: str) -> list[str]:
    """Lock-файлы, изменённые в рабочем дереве (правка кодера). Lock перегенерирует скрипт
    (config/lock/<repo>.sh) или CI-джоба conan-lock-update, не модель (adcu !2875: conan.lock руками)."""
    out = _run(["git", "-C", wt, "status", "--porcelain", "--untracked-files=no"]).stdout
    return [ln[3:].strip() for ln in out.splitlines() if ln[3:].strip().endswith(".lock")]


_DEPS = re.compile(r"(^|/)conanfile\.py$|^script/conan\.sh$")


def needs_lock_update(wt: str) -> bool:
    """Правка кодера меняет зависимости (conanfile.py репы или пакета в ней, script/conan.sh, исходники пакета в
    репе) — lock устарел.
    18.11, ADAS-54976: requires("rc/…@atom/adcu") без перегенерации lock — сборка adcu упала «not in lockfile»."""
    out = _run(["git", "-C", wt, "status", "--porcelain", "-uall"]).stdout
    return any(lock_dep(wt, ln[3:].strip().split(" -> ")[-1]) for ln in out.splitlines())


_INREPO = re.compile(r"^app/atom/([^/]+)/")


def lock_dep(wt: str, path: str) -> bool:
    """Файл влияет на lock: conanfile.py / script/conan.sh — или исходник пакета внутри репы (app/atom/<x>/ с
    conanfile.py): ревизия такого рецепта — хеш исходников (revision_mode hash), lock держит её, и без перегенерации
    сборка берёт из кэша СТАРУЮ ревизию — verify проверяет не тот код (ADAS-54976, 18.11)."""
    if _DEPS.search(path):
        return True
    m = _INREPO.match(path)
    return bool(m) and os.path.isfile(os.path.join(wt, "app", "atom", m.group(1), "conanfile.py"))


LOCK_BY_CI = ("adas/mw/adcu/adcu_soc_sw",)  # в CI есть conan-lock-update (.gitlab/conan_lock.yml)


def lock_by_ci(settings) -> tuple[str, ...]:
    """Проекты, где lock в MR пишет CI-джоба conan-lock-update (settings `lock_ci_update`, иначе LOCK_BY_CI)."""
    got = settings.get("lock_ci_update", None) if settings is not None else None
    return tuple(got) if got else LOCK_BY_CI


def _restore_locks(wt: str) -> None:
    for f in touched_locks(wt):
        _run(["git", "-C", wt, "checkout", "HEAD", "--", f])


@contextlib.contextmanager
def local_lock(settings, project: str, wt: str, log=None, force: bool = False):
    """Lock для локальной сборки — единственное место перегенерации (правка, слияние target, бамп пинов).
    Перегенерирует, если правка меняет зависимости (needs_lock_update) или lock в MR пишет CI (lock_by_ci: lock
    ветки отстаёт до прогона conan-lock-update — 08.12 adcu!3047 «not in lockfile» после подъёма пинов). На выходе
    у lock_by_ci lock — как в HEAD: в коммит не кладём, источник один — CI (иначе conan-lock-check красный);
    остальные репы — lock остаётся в правке (их CI без lock-джобы падает «not in lockfile»).
    force — зависимости точно правлены (бамп пинов). → None — не нужно или скрипта нет; True — свежий;
    False — зависимости правлены, а lock не перегенерировался."""
    ci = project in lock_by_ci(settings)
    deps = force or needs_lock_update(wt)
    regen = lock_update(project, wt, log) if deps or ci else None
    if regen is False and not deps:  # освежали только отставание от CI — сборка с lock ветки
        _restore_locks(wt)
        regen = None
    try:
        yield regen
    finally:
        if ci:
            _restore_locks(wt)


def land_check(settings, project: str, wt: str, log=None) -> str:
    """Общий шлюз перед коммитом правки модели (gitlab_comments, task): lock-файлы → стиль репы → сборка.
    → '' — можно коммитить; иначе причина (правка уже откатана). Чекаут с непустой правкой.
    Lock для сборки — local_lock."""
    BASE_RED.pop(project, None)  # список «красные и на базе» — только этой проверки
    locks = touched_locks(wt)
    if locks:  # lock — только скрипт/CI
        discard(wt, "HEAD")
        return f"кодер правил lock-файл ({', '.join(locks)}) — откатил"
    with local_lock(settings, project, wt, log) as regen:
        if regen is False:
            discard(wt, "HEAD")
            return "lock не перегенерировался после правки conanfile (config/lock) — откатил"
        precommit_fix(wt, log=log)  # стиль — до сборки, чтобы собиралось то, что уйдёт в пуш; не блокирует
        from orchestrator.core.services.vcs.clang_format import format_changed

        format_changed(wt, log)  # clang-format версии CI — даже если pre-commit не поднялся (adas/replay!67)
        if not build_configured(settings, project, wt):
            log and log.info(f"build-gate не настроен для {project} — НЕ пушу (verify обязателен)")
            return f"нет verify для {project} (config/verify) — не пушу"
        ok = build_ok(settings, project, wt, log, require=True)
    if not ok and _LAST_INFRA.get(project):
        path = _LAST_LOG.get(project, "")
        return f"{INFRA_PREFIX} — {_LAST_INFRA[project]}" + (f" (лог: {path})" if path else "")
    if not ok and _LAST_TIMEOUT.get(project):
        return f"сборка не уложилась в {_LAST_TIMEOUT[project]} с — прервана (не ошибка кода; лог не сохранён)"
    if not ok:
        text = last_build_log(project)
        why = red_reason(text)
        path = _LAST_LOG.get(project, "")
        pre = base_red(settings, project, wt, text, log) if why.startswith("упали тесты") else []
        if pre:  # те же тесты красные и без правки — не её вина; push можно, MR скажет (ADAS-55754)
            BASE_RED[project] = pre
            log and log.info(f"build-gate {project}: красные и на базе без правки — {', '.join(pre[:5])}; не блокирую")
            return ""
        return "сборка красная" + (f" — {why}" if why else "") + (f" (лог: {path})" if path else "")
    return ""


# --- красное на базе ------------------------------------------------------------------------------------------
# 01.12 ADAS-55754 (parking_node): NodeInterfaceSmokeTest.UnchangedIviOutputs_AreNotResent красный в окружении демона
# и на чистом develop (в CI зелёный) — задача 5 сборок чинила чужой тест и встала «не пушу».
BASE_RED: dict[str, list[str]] = {}  # проект → тесты, красные и на базе (последний land_check); MR их называет
_BASE_CACHE: dict[tuple[str, str], list[str] | None] = {}


def failed_cases(text: str) -> list[str]:
    """Упавшие gtest-кейсы (итог «[  FAILED  ] Suite.Name», без времени) — по порядку, без повторов."""
    return list(dict.fromkeys(re.findall(r"^\[  FAILED  \] (\w+(?:/\w+)*\.\w+(?:/\d+)?)\s*(?:\(|$)", text, re.M)))


def base_red(settings, project: str, wt: str, text: str, log=None) -> list[str]:
    """Упали только тесты, и ВСЕ они красные на базе (HEAD чекаута без правки, отдельный клон, тот же verify) →
    их имена; иначе [] (правка виновата / база зелёная / не узнать). База по sha кэшируется в процессе."""
    now = failed_cases(text)
    if not now:
        return []
    sha = run_git(wt, "rev-parse", "HEAD").stdout.strip()
    if not sha:
        return []
    key = (project, sha)
    if key not in _BASE_CACHE:
        _BASE_CACHE[key] = _build_base(settings, project, wt, sha, log)
    base = _BASE_CACHE[key]
    return now if base is not None and set(now) <= set(base) else []


def _build_base(settings, project: str, wt: str, sha: str, log=None) -> list[str] | None:
    """Сборка базы в var/baseline/<репо>-<sha> → упавшие кейсы ([] — зелёная); None — не собралась/не узнать."""
    d = os.path.join(paths.ROOT, "var", "baseline", f"{project.rsplit('/', 1)[-1]}-{sha[:12]}")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(os.path.dirname(d), exist_ok=True)
    try:
        if _run(["git", "clone", "-q", "--shared", "--no-checkout", wt, d]).returncode != 0:
            return None
        if _run(["git", "-C", d, "checkout", "-q", sha]).returncode != 0:
            return None
        if os.path.exists(os.path.join(d, ".gitmodules")):
            from orchestrator.core.services.vcs.checkout import apply_skips

            apply_skips(settings, project, d)  # клон базы — как клон демона: без тяжёлых подмодулей и LFS
            _run(["git", "-C", d, "submodule", "update", "--init", "--recursive", "-q"])
        log and log.info(f"build-gate {project}: красные тесты — сверяю с базой {sha[:9]} без правки")
        prev = (_LAST_LOG.get(project), _LAST_INFRA.get(project), _LAST_TIMEOUT.get(project))
        ok = build_ok(settings, project, d, log, require=True)
        text = last_build_log(project) if not ok else ""
        infra = _LAST_INFRA.get(project) or _LAST_TIMEOUT.get(project)
        # итог гейта — правки, не базы: лог/флаги возвращаются (land_check и ход починки читают их после)
        for store, v in zip((_LAST_LOG, _LAST_INFRA, _LAST_TIMEOUT), prev):
            store.pop(project, None)
            if v:
                store[project] = v
        if ok:
            return []
        if infra or not red_reason(text).startswith("упали тесты"):
            return None  # база не собралась — сравнивать не с чем
        return failed_cases(text)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def build_configured(settings, project: str, wt: str = "") -> bool:
    """Есть ли build-gate для репы: свой скрипт, settings.builds или conan-рецепт с тестами в wt (verify_cmd)."""
    return verify_cmd(settings, project, wt)[0] is not None
