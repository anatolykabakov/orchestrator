"""ensure_repo — рабочее дерево на ветке MR для пишущих джоб (gitlab-comments/fix-pipeline).

Все репы живут в workspace (~/atom/<имя>, или явный путь из settings.checkouts): есть —
fetch+checkout ветки MR в ней (тёплый build-кеш); нет — полный клон туда же. Сеть — HTTPS+PAT
через `-c url…insteadOf` на команду (в контейнере нет SSH), PAT в конфиг репы не пишется.

Всегда возвращает дерево, ВЫВЕРЕННОЕ на ветке MR (дефолтные ветки у нас не
стандартизированы — navigation=dev, adcu/lmb=master — и могут устареть). None — если
не удалось.
"""

from __future__ import annotations

from orchestrator import paths
import fcntl
import os
import re
import shutil
import subprocess
import threading
from contextlib import contextmanager

def _safe(**extra) -> dict:
    from orchestrator.services.identity import safe_env

    return safe_env(**extra)


_ENV = _safe(GIT_TERMINAL_PROMPT="0")  # не висеть на запросе кредов (headless); без паролей демона


def git(path: str, *args: str, env=None, timeout=None) -> subprocess.CompletedProcess:
    """`git -C path …` — одна функция на все локальные команды по чекауту (27.11, ревью: было 5 хелперов и 42 прямых
    subprocess.run(["git", …])). Сеть с повтором без прокси — git_net; таймаут — как у subprocess (TimeoutExpired)."""
    return subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, env=env, timeout=timeout)


run_git = git  # имя для модулей со своей внутренней git() (precommit_fix, ride_pin) — без рекурсии


def git_out(path: str, *args: str) -> str:
    return git(path, *args).stdout


def git_ok(path: str, *args: str, timeout: int = 30) -> str:
    """Вывод git без хвостовых пробелов; ошибка, таймаут или нет git — ''."""
    try:
        r = git(path, *args, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def _run(args: list[str], timeout: int = 900) -> subprocess.CompletedProcess:
    r = _bounded(args, timeout=timeout, env=_ENV)
    return r if r is not None else subprocess.CompletedProcess(args, 124, "", f"таймаут {timeout} с")


def _bounded(cmd, *, timeout: int, shell: bool = False, cwd=None, env=None):
    """subprocess с потолком времени: зависшая сборка/fetch держала поток джобы и repo_lock навсегда (ревью
    кода, M7). Своя группа процессов — по таймауту гасим всё дерево (shell=True: иначе живут дети). None — таймаут."""
    import signal

    p = subprocess.Popen(
        cmd,
        shell=shell,
        cwd=cwd,
        env=env if env is not None else _safe(),  # сборки/lock-скрипты гоняют код модели — без паролей демона
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.communicate()
        return None
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def _set_identity(wt: str) -> None:
    """Автор коммитов демона в клоне (git.author_name / git.author_email), а не 'Your Name'."""
    from orchestrator.services.identity import git_author

    name, email = git_author()
    _run(["git", "-C", wt, "config", "user.name", name])
    _run(["git", "-C", wt, "config", "user.email", email])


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
    script = os.path.join(_VERIFY_DIR, project.replace("/", "__") + ".sh")
    if os.path.isfile(script):
        return f"bash {script}", "config/verify"
    builds = (settings.get("builds") if settings is not None else None) or {}
    if isinstance(builds, dict) and builds.get(project):
        return builds[project], "settings.builds"
    if wt and _conan_with_tests(wt):
        return f"bash {os.path.join(_VERIFY_DIR, '_conan.sh')}", "по умолчанию (conan)"
    return None, ""


def build_ok(settings, project: str, wt: str, log=None, require: bool = False) -> bool:
    """Build-gate (сборка+тесты) перед пушем — команда verify_cmd.

    require=True: нет команды → НЕ verified → False,
    пуш невозможен, пока не сказано, как собирать. require=False — мягкий (fix_pipeline).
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
        log.info(f"build-gate {project}: сборка…" + (f" (verify {origin})" if origin.startswith("по умолч") else ""))
    limit = int((settings.get("build_timeout_s") if settings else None) or 7200)
    retries = int((settings.get("build_infra_retries") if settings else None) or 2)
    pause = float((settings.get("build_infra_pause_s") if settings else None) or 60)
    from orchestrator.services.vcs.heavy import slot

    _LAST_INFRA.pop(project, None)
    _LAST_LOG.pop(project, None)  # причина красной — только из ЭТОЙ сборки (26.11: таймаут брал вчерашний лог)
    _LAST_TIMEOUT.pop(project, None)
    for attempt in range(retries + 1):
        with slot(f"verify {project}", log):  # одна тяжёлая работа на машину (services/vcs/heavy.py)
            r = _bounded(cmd, timeout=limit, shell=True, cwd=wt)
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
            log.info(
                f"build-gate {project}: КРАСНЫЙ — {(r.stderr or r.stdout)[-200:].strip()}"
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
    r"No matching distribution found",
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
            r = subprocess.run([exe, "run", "--files", *files], cwd=wt, capture_output=True, text=True, timeout=900)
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


_FOREIGN = "orc-foreign-untracked"  # внутри .git: в git status не виден, info/exclude не трогаем


def _gitdir(wt: str) -> str:
    return _run(["git", "-C", wt, "rev-parse", "--absolute-git-dir"]).stdout.strip()


def remember_foreign(wt: str) -> list[str]:
    """Неотслеживаемое, что уже лежит в общем чекауте (чужие каталоги, вложенные репы, worktree
    Claude) — запомнить, чтобы `stage_all` не закоммитил его вместе с нашей правкой."""
    out = _run(["git", "-C", wt, "ls-files", "--others", "--exclude-standard", "--directory"]).stdout
    paths = [ln for ln in out.splitlines() if ln.strip()]
    gd = _gitdir(wt)
    if gd:
        with open(os.path.join(gd, _FOREIGN), "w", encoding="utf-8") as f:
            f.write("\n".join(paths))
    return paths


def stage_all(wt: str) -> None:
    """`git add -A` без чужого неотслеживаемого (см. remember_foreign): наши новые файлы — в индекс,
    то, что лежало в чекауте до нас, git даже не открывает (pathspec :(exclude) — вложенные репы и
    чужие worktree не ломают add)."""
    gd = _gitdir(wt)
    path = os.path.join(gd, _FOREIGN) if gd else ""
    foreign = []
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            foreign = [ln.rstrip("/") for ln in f.read().splitlines() if ln.strip()]
    # ссылки на подмодули правкой не меняем: кодер их не трогает, а грязный подмодуль от прошлого MR
    # иначе уезжает в коммит (adcu !2841: atom_addon переставлен на коммит !2875)
    subs = (
        [
            ln.split(" ", 1)[1]
            for ln in _run(
                ["git", "-C", wt, "config", "-f", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$"]
            ).stdout.splitlines()
            if " " in ln
        ]
        if os.path.exists(os.path.join(wt, ".gitmodules"))
        else []
    )
    _run(["git", "-C", wt, "add", "-A", "--", ".", *(f":(exclude){p}" for p in foreign + subs)])


def git_authurl(gitlab, project: str) -> str | None:
    """HTTPS+PAT-remote для git-операций из контейнера. origin постоянных чекаутов — SSH
    (`git@gitlab.int`), а контейнер SSH не умеет (nc/ключей нет); fetch/rebase/push через
    origin падали молча. Отдаём эфемерный URL (PAT в конфиг чекаута НЕ пишем)."""
    if hasattr(gitlab, "host") and hasattr(gitlab, "token"):
        return f"https://oauth2:{gitlab.token()}@{gitlab.host()}/{project}.git"
    return None


def push_branch(wt: str, branch: str, log=None, remote: str | None = None) -> bool:
    """Реальный git push ветки MR из рабочего дерева. True только при успехе.

    remote — HTTPS+PAT URL (origin чекаута — SSH, из контейнера не пушится). Без пуша
    gitlab-comments/fix-pipeline резолвили треды, не запушив правку (ложное «адресовано»).
    """
    if not wt or not branch:
        return False
    r = git_net(["git", "-C", wt, "push", remote or "origin", f"HEAD:{branch}"], log=log, what=f"push {branch}")
    if r.returncode != 0 and log:
        log.info(f"push {branch} упал: {(r.stderr or r.stdout)[:160]}")
    return r.returncode == 0


def _ws(settings) -> str:
    return os.path.realpath(os.path.expanduser(settings.get("workspace", "~/atom")))


def _origin_is(dest: str, project: str) -> bool:
    url = _run(["git", "-C", dest, "remote", "get-url", "origin"]).stdout.strip()
    return url.removesuffix(".git").removesuffix("/").endswith("/" + project) or url.removesuffix(".git").endswith(
        ":" + project
    )


def checkout_path(settings, project: str) -> str:
    """Где лежит чекаут репы (без git-операций): явный из `checkouts`, иначе `<workspace>/<имя>`
    (как ~/atom/navigation). Каталог с таким именем занят другой репой → `<workspace>/<group__имя>`."""
    base = (settings.get("checkouts", {}) or {}).get(project)
    if base:
        return os.path.realpath(os.path.expanduser(base))
    ws = _ws(settings)
    dest = os.path.join(ws, project.rsplit("/", 1)[-1])
    if os.path.isdir(os.path.join(dest, ".git")) and not _origin_is(dest, project):
        dest = os.path.join(ws, project.replace("/", "__"))
    elif os.path.exists(dest) and not os.path.isdir(os.path.join(dest, ".git")):
        dest = os.path.join(ws, project.replace("/", "__"))
    return dest


def daemon_path(settings, project: str) -> str:
    """Где демон держит СВОЙ чекаут репы: отдельный клон `<workspace>/.orc/<имя>`. Ручные чекауты в
    ~/atom демон не переключает и не коммитит из них (10.11 в общем workspace: переключение веток,
    чужие dms/ и .claude/worktrees в коммитах, брошенные коммиты кодера)."""
    return os.path.join(_ws(settings), ".orc", os.path.basename(checkout_path(settings, project)))


def _link_ignored(settings, project: str, user: str, dest: str, log=None) -> None:
    """Каталоги вне git, нужные сборке/lock (adcu: depend/sdk, fuze, …), — симлинки на ручной чекаут.
    `checkout_links.<project>`: маски путей; ссылаем только то, что git игнорирует и чего в клоне нет."""
    import glob

    for pat in (settings.get("checkout_links", {}) or {}).get(project, []) or []:
        for src in glob.glob(os.path.join(user, pat)):
            rel = os.path.relpath(src, user)
            dst = os.path.join(dest, rel)
            if os.path.lexists(dst):
                continue
            if _run(["git", "-C", user, "check-ignore", "-q", rel]).returncode != 0:
                continue  # в git (сабмодуль и т.п.) — придёт своим путём
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.symlink(src, dst)
            if log:
                log.info(f"{project}: {rel} → ссылка на ручной чекаут")


def _auth(gitlab) -> list[str]:
    """`-c url.<https+PAT>.insteadOf=…` на одну команду: SSH-адреса (origin, сабмодули) идут по
    HTTPS+PAT — в контейнере SSH нет. PAT в конфиг репы не пишем (git передаёт -c и в дочерние
    git сабмодулей)."""
    host, pat = gitlab.host(), gitlab.token()
    out = []
    for rw in (f"git@{host}:", f"ssh://git@{host}/", f"https://{host}/"):
        out += ["-c", f"url.https://oauth2:{pat}@{host}/.insteadOf={rw}"]
    return out


_NET_ERR = re.compile(
    r"proxy|SOCKS|port 1080|Failed to connect|Could not resolve|unable to access|"
    r"Connection (?:refused|reset|timed out)|early EOF",
    re.I,
)
_HOST = re.compile(r"https://(?:[^@/\s]+@)?([^/\s]+)/")


def git_net(args: list[str], host: str = "", log=None, what: str = ""):
    """Сетевая git-команда (`["git", ...]`); упала СЕТЕВОЙ ошибкой — повтор напрямую, без прокси из
    ~/.gitconfig (http.<gitlab>.proxy → SOCKS:1080 с dev-хоста; туннель рвётся, а прямой доступ у
    демона есть). Отказ по существу (lease, права, конфликт) не повторяем — повторный push вреден."""
    r = _run(args)
    if r.returncode == 0 or not _NET_ERR.search(r.stderr or ""):
        return r
    host = host or next((m.group(1) for a in args for m in [_HOST.search(a)] if m), "")
    if not host:
        return r
    if log:
        err = re.sub(r"oauth2:[^@]+@", "oauth2:***@", (r.stderr or "").strip().splitlines()[-1])
        log.warn(f"{what or 'git'}: сеть через прокси упала ({err[:140]}) — повтор напрямую")
    return _run([args[0], "-c", f"http.https://{host}/.proxy=", "-c", "http.proxy=", *args[1:]])


def _git_net(auth: list[str], gitlab, args: list[str], log=None, what: str = ""):
    return git_net(["git", *auth, *args], gitlab.host(), log, what)


def abort_unfinished(wt: str, log=None) -> list[str]:
    """Незаконченный merge / rebase / cherry-pick в чекауте (демон убит посреди слияния — docker kill
    15.11, replay!64 остался с конфликтами) → abort. `checkout -- .` такое дерево не чистит: индекс с
    конфликтами и MERGE_HEAD переживают его, и следующий ход видит чужое полуслияние."""
    gd = _run(["git", "-C", wt, "rev-parse", "--git-dir"]).stdout.strip()
    if not gd:
        return []
    gd = gd if os.path.isabs(gd) else os.path.join(wt, gd)
    done = []
    for marker, cmd in (
        ("MERGE_HEAD", "merge"),
        ("rebase-merge", "rebase"),
        ("rebase-apply", "rebase"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("REVERT_HEAD", "revert"),
    ):
        if os.path.exists(os.path.join(gd, marker)) and cmd not in done:
            _run(["git", "-C", wt, cmd, "--abort"])
            done.append(cmd)
    if done and log:
        log.warn(f"{wt}: незаконченный {', '.join(done)} — abort")
    return done


_OWN_MARK = "orc-daemon-clone"


def _mark_own(dest: str) -> None:
    try:
        open(os.path.join(dest, ".git", _OWN_MARK), "w").close()
    except OSError:
        pass


def _is_own(dest: str) -> bool:
    """Клон демона: метка (с 26.11) или локальный git-автор, который демон ставит каждому своему клону
    (_set_identity) — у клонов, сделанных руками, его нет."""
    from orchestrator.services.identity import git_author

    if os.path.exists(os.path.join(dest, ".git", _OWN_MARK)):
        return True
    # 27.11 (ревью): именно почта демона — ручной клон с локальным автором человека (.orc/ldw) иначе считался своим
    # и вычищался (checkout -- ., clean -ffdq)
    email = _run(["git", "-C", dest, "config", "--local", "user.email"]).stdout.strip()
    own = bool(email) and email == git_author()[1]
    if own:
        _mark_own(dest)
    return own


def ensure_repo(settings, gitlab, project: str, branch: str, log=None) -> str | None:
    """Рабочее дерево репы на ветке MR в состоянии origin — в своём клоне демона (daemon_path).
    Клона нет — локальный клон ручного чекаута (объекты жёсткими ссылками) или, если ручного нет,
    клон с GitLab; дальше fetch + checkout ветки, чистка дерева (тёплый кэш сборки между MR)."""
    # live = боевой GitlabLive (есть host/token); fake = офлайн-тест (git не трогаем)
    live = hasattr(gitlab, "host") and hasattr(gitlab, "token")
    user = checkout_path(settings, project)
    dest = daemon_path(settings, project)
    if not live:
        if (settings.get("checkouts", {}) or {}).get(project):
            return user  # фейк — путь из checkouts как есть
        return f"/worktree/{project}"  # офлайн-фейк: символ. путь (фейк-кодер); lint отсеет сам
    if not branch:
        return None
    auth = _auth(gitlab)
    if not os.path.isdir(os.path.join(dest, ".git")):
        if os.path.exists(dest) and os.listdir(dest):
            if log:
                log.warn(f"{project}: {dest} занят и это не git-репа")
            return None
        url = f"git@{gitlab.host()}:{project}.git"
        if os.path.isdir(os.path.join(user, ".git")):
            # локальный клон ручного чекаута: объекты — жёсткими ссылками (места не занимает, gc в
            # ручной репе клону не вредит), origin — как у ручного (SSH), дальше fetch с GitLab
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            r = _run(["git", "clone", "-q", "--no-checkout", user, dest])
            origin = _run(["git", "-C", user, "remote", "get-url", "origin"]).stdout.strip() or url
            _run(["git", "-C", dest, "remote", "set-url", "origin", origin])
        else:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            r = _git_net(auth, gitlab, ["clone", "-q", "--no-checkout", url, dest], log, f"clone {project}")
        if r.returncode != 0:
            if log:
                log.info(f"clone {project} → {dest} упал: " f"{(r.stderr or '').replace(gitlab.token(), '***')[:160]}")
            return None
        if log:
            log.info(f"{project}: свой чекаут демона {dest}")
        _mark_own(dest)
    elif not _is_own(dest):
        # 26.11 (ревью сессий ADAS-55322): в .orc лежал ручной partial-клон с незапушенными коммитами человека —
        # демон делал `checkout -- .` и `checkout -f -B` поверх. Не свой клон — не чистим и не переключаем.
        if log:
            log.warn(f"{project}: {dest} — не клон демона (нет метки и git-автора демона) — не трогаю; "
                     "перенеси свою работу оттуда или удали каталог, демон склонирует свой")
        return None
    # чистое дерево (ДО кодера): сносим правки рабочего дерева и build, фетчим и переключаемся на ветку
    # MR в состоянии origin (локальное затирается, клон — только демона).
    abort_unfinished(dest, log)
    _run(["git", "-C", dest, "checkout", "--", "."])
    _run(["git", "-C", dest, "clean", "-ffdq"])
    _run(["rm", "-rf", os.path.join(dest, "build")])
    r = _git_net(auth, gitlab, ["-C", dest, "fetch", "origin", branch], log, f"fetch {project}@{branch}")
    if r.returncode != 0:
        if log:
            log.warn(
                f"{project}: fetch {branch} не прошёл и без прокси — чекаута нет "
                f"({(r.stderr or '').replace(gitlab.token(), '***').strip()[-160:]})"
            )
        return None
    r = _run(["git", "-C", dest, "checkout", "-q", "-f", "-B", branch, "FETCH_HEAD"])
    if r.returncode != 0:
        if log:  # раньше молча: в задаче — «нет чекаута» без причины (ревью 26.11)
            log.warn(f"{project}: checkout {branch} не прошёл — чекаута нет ({(r.stderr or '').strip()[-200:]})")
        return None
    # остальные ветки origin/* — тоже свежие: по origin/<target> ревью считает дифф MR и merge-base,
    # модель смотрит git log/diff других веток (без этого target отставал на дни — чужие коммиты в «диффе MR»)
    _git_net(auth, gitlab, ["-C", dest, "fetch", "-q", "--prune", "origin"], log, f"fetch {project} (все ветки)")
    _link_ignored(settings, project, user, dest, log)
    remember_foreign(dest)
    _set_identity(dest)
    if os.path.exists(os.path.join(dest, ".gitmodules")):
        # правки в подмодулях от прошлого MR (кодер правил depend/atom_addon) иначе держат подмодуль
        # на старом коммите — update без -f молча не переключает
        reset_submodules(dest)
        _run(["git", *auth, "-C", dest, "submodule", "update", "--init", "--recursive", "-f", "--depth", "1"])
    return dest


def reset_submodules(wt: str) -> None:
    """Подмодули — в точности на коммиты, записанные в HEAD: снять их правки и неотслеживаемое и
    переключить. Вызывается после каждого отката рабочего дерева: `reset --hard` основной репы
    подмодули не трогает (adcu !2875 → !2819: чужой atom_addon с правками кодера в сборке)."""
    if not os.path.exists(os.path.join(wt, ".gitmodules")):
        return
    _run(["git", "-C", wt, "submodule", "foreach", "--recursive", "-q", "git reset -q --hard; git clean -ffdq"])
    _run(["git", "-C", wt, "submodule", "update", "-q", "--init", "--recursive", "-f"])


def fresh_worktree(settings, gitlab, project: str, base: str, new_branch: str, log=None) -> str | None:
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


class RepoBusy(RuntimeError):
    """Репа занята другой джобой (repo_lock(wait=False))."""


_held = threading.local()  # репы, чей лок держит текущий поток — вложенный repo_lock не дедлочит


@contextmanager
def repo_lock(lock_dir: str, project: str, wait: bool = True):
    """Блокирующий flock на репу: checkout→commit→push одной репы не пересекаются ни между процессами
    (демон и ручной `orc run` в общем workspace ~/atom), ни между параллельными джобами демона (flock
    на своём open() у каждого потока — потоки одного процесса тоже исключают друг друга). Ждёт, а не
    пропускает — работа по задаче не теряется из-за соседа; wait=False — занято → RepoBusy.
    Повторный вход того же потока в ту же репу — без нового flock. Kernel сбрасывает лок при краше."""
    held = _held.__dict__.setdefault("repos", set())
    if project in held:
        yield
        return
    os.makedirs(lock_dir, exist_ok=True)
    f = open(os.path.join(lock_dir, f"repo-{project.replace('/', '__')}.lock"), "w")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as e:
            raise RepoBusy(f"репа {project} занята другой джобой") from e
        held.add(project)
        try:
            yield
        finally:
            held.discard(project)
            fcntl.flock(f, fcntl.LOCK_UN)
    finally:
        f.close()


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


def discard(wt: str, ref: str = "HEAD") -> None:
    """Откатить рабочее дерево к ref целиком: правки и новые файлы (stage_all, затем reset --hard) и
    подмодули — на коммиты ref. Единственный способ отката правки кодера (раньше — 11 копий, и сброс
    подмодулей приходилось дописывать в каждую)."""
    stage_all(wt)
    _run(["git", "-C", wt, "reset", "-q", "--hard", ref])
    reset_submodules(wt)


LOCK_BY_CI = ("adas/mw/adcu/adcu_soc_sw",)  # в CI есть conan-lock-update (.gitlab/conan_lock.yml)


def lock_by_ci(settings) -> tuple[str, ...]:
    """Проекты, где lock в MR пишет CI-джоба conan-lock-update (settings `lock_ci_update`, иначе LOCK_BY_CI)."""
    got = settings.get("lock_ci_update", None) if settings is not None else None
    return tuple(got) if got else LOCK_BY_CI


def land_check(settings, project: str, wt: str, log=None) -> str:
    """Общий шлюз перед коммитом правки модели (gitlab_comments, task): lock-файлы → стиль репы → сборка.
    → '' — можно коммитить; иначе причина (правка уже откатана). Чекаут с непустой правкой.
    Правка зависимостей: lock перегенерируется скриптом только для локальной сборки и в коммит не идёт — lock в MR
    пишет CI-джоба conan-lock-update."""
    locks = touched_locks(wt)
    if locks:  # lock — только скрипт/CI
        discard(wt, "HEAD")
        return f"кодер правил lock-файл ({', '.join(locks)}) — откатил"
    regen = None
    if needs_lock_update(wt):  # правка зависимостей — lock скриптом, но ТОЛЬКО для локальной сборки (см. ниже)
        regen = lock_update(project, wt, log)
        if regen is False:
            discard(wt, "HEAD")
            return "lock не перегенерировался после правки conanfile (config/lock) — откатил"
    precommit_fix(wt, log=log)  # стиль — до сборки, чтобы собиралось то, что уйдёт в пуш; не блокирует
    from orchestrator.services.vcs.clang_format import format_changed

    format_changed(wt, log)  # clang-format версии CI — даже если pre-commit не поднялся (adas/replay!67)
    if not build_configured(settings, project, wt):
        log and log.info(f"build-gate не настроен для {project} — НЕ пушу (verify обязателен)")
        return f"нет verify для {project} (config/verify) — не пушу"
    ok = build_ok(settings, project, wt, log, require=True)
    if regen and project in lock_by_ci(settings):
        # lock в коммит не кладём: его пишет CI-джоба conan-lock-update (коммит CI Robot) — один источник lock;
        # перегенерированный нужен был только чтобы строгий install собрал правку локально (18.11).
        # Репы без такой джобы (replay, LMB) — lock коммитится как раньше, иначе их CI «not in lockfile»
        for f in touched_locks(wt):
            _run(["git", "-C", wt, "checkout", "HEAD", "--", f])
    if not ok and _LAST_INFRA.get(project):
        path = _LAST_LOG.get(project, "")
        return f"{INFRA_PREFIX} — {_LAST_INFRA[project]}" + (f" (лог: {path})" if path else "")
    if not ok and _LAST_TIMEOUT.get(project):
        return f"сборка не уложилась в {_LAST_TIMEOUT[project]} с — прервана (не ошибка кода; лог не сохранён)"
    if not ok:
        why = red_reason(last_build_log(project))
        path = _LAST_LOG.get(project, "")
        return "сборка красная" + (f" — {why}" if why else "") + (f" (лог: {path})" if path else "")
    return ""


def build_configured(settings, project: str, wt: str = "") -> bool:
    """Есть ли build-gate для репы: свой скрипт, settings.builds или conan-рецепт с тестами в wt (verify_cmd)."""
    return verify_cmd(settings, project, wt)[0] is not None


def save_patch(wt: str, dest: str) -> None:
    """Правка (с новыми файлами) → патч в dest; чекаут не трогается."""
    stage_all(wt)
    patch = run_git(wt, "diff", "--cached").stdout
    run_git(wt, "reset", "-q")
    with open(dest, "w", encoding="utf-8") as f:
        f.write(patch)


def dry_patch(wt: str, dest: str) -> None:
    """dry: правка → патч в dest, чекаут откатан."""
    stage_all(wt)
    patch = run_git(wt, "diff", "--cached").stdout
    with open(dest, "w", encoding="utf-8") as f:
        f.write(patch)
    discard(wt, "HEAD")
