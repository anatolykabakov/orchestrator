"""Клоны и worktree демона в workspace: ensure_repo (дерево на ветке MR), fresh_worktree, пути чекаутов,
метка «клон демона», лок репы между процессами."""

from __future__ import annotations

import fcntl
import os
import threading
from contextlib import contextmanager
from orchestrator.core.services.vcs.net import _auth, _git_net
from orchestrator.core.services.vcs.run import _run
from orchestrator.core.services.vcs.worktree import remember_foreign, reset_submodules


def _set_identity(wt: str) -> None:
    """Автор коммитов демона в клоне (git.author_name / git.author_email), а не 'Your Name'."""
    from orchestrator.core.services.identity import git_author

    name, email = git_author()
    _run(["git", "-C", wt, "config", "user.name", name])
    _run(["git", "-C", wt, "config", "user.email", email])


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
    from orchestrator.core.services.identity import git_author

    if os.path.exists(os.path.join(dest, ".git", _OWN_MARK)):
        return True
    # 27.11 (ревью): именно почта демона — ручной клон с локальным автором человека (.orc/ldw) иначе считался своим
    # и вычищался (checkout -- ., clean -ffdq)
    email = _run(["git", "-C", dest, "config", "--local", "user.email"]).stdout.strip()
    own = bool(email) and email == git_author()[1]
    if own:
        _mark_own(dest)
    return own


# Ключи .git/config, через которые git сам запускает команду: модель с правом правки клона могла бы вписать туда
# свою — и её выполнил бы следующий git демона (ревью 28.11). Правка .git модели запрещена (opencode-agents.json),
# а при каждой подготовке клона ключи и hooks всё равно сбрасываются.
_EXEC_KEYS = ("core.fsmonitor", "core.hooksPath", "core.sshCommand", "core.pager", "core.editor", "diff.external")


def _sanitize_git(dest: str, log=None) -> None:
    for key in _EXEC_KEYS:
        if _run(["git", "-C", dest, "config", "--local", "--get-all", key]).stdout.strip():
            _run(["git", "-C", dest, "config", "--local", "--unset-all", key])
            if log:
                log.warn(f"{dest}: в .git/config был {key} — снят (git запускал бы его команду)")
    hooks = os.path.join(dest, ".git", "hooks")
    for name in os.listdir(hooks) if os.path.isdir(hooks) else []:
        if not name.endswith(".sample"):
            try:
                os.remove(os.path.join(hooks, name))
            except OSError:
                pass
            if log:
                log.warn(f"{dest}: hook {name} удалён (демон хуков в своих клонах не ставит)")


def apply_skips(settings, project: str, dest: str) -> None:
    """Не тянуть тяжёлое, что не нужно правке и сборке (05.12, adas-zomb-4: диск — узкое место, depend/psd_weights
    adcu_soc_sw — 2.3 ГБ из 3.4): checkout_skip_submodules.<project> — пути подмодулей → submodule.<имя>.update=none
    (update --init/--recursive их не клонирует и не переключает); checkout_skip_lfs — проекты, где LFS-файлы остаются
    указателями (smudge --skip). Локальный конфиг клона: действует на все последующие update/reset этого клона."""
    skip = set((settings.get("checkout_skip_submodules", {}) or {}).get(project) or [])
    if skip and os.path.exists(os.path.join(dest, ".gitmodules")):
        r = _run(["git", "-C", dest, "config", "-f", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$"])
        for ln in (r.stdout or "").splitlines():
            key, _, path = ln.partition(" ")
            if path.strip() in skip:
                name = key[len("submodule.") : -len(".path")]
                _run(["git", "-C", dest, "config", "--local", f"submodule.{name}.update", "none"])
    if project in (settings.get("checkout_skip_lfs", []) or []):
        _run(["git", "-C", dest, "config", "--local", "filter.lfs.smudge", "git-lfs smudge --skip -- %f"])
        _run(["git", "-C", dest, "config", "--local", "filter.lfs.process", "git-lfs filter-process --skip"])


def sync_submodules(dest: str, gitlab, log=None) -> bool:
    """Подмодули — на gitlink текущего HEAD: снять правки, переключить, дотянуть недостающие коммиты (HTTPS+PAT).
    29.11 (бэклог, ADAS-55324): после слияния target с новым gitlink без конфликта рабочее дерево подмодуля оставалось
    на старом коммите — сборка шла со старым atom_addon. Сбой update раньше молча игнорировался."""
    if not os.path.exists(os.path.join(dest, ".gitmodules")):
        return True
    reset_submodules(dest)
    r = _run(["git", *_auth(gitlab), "-C", dest, "submodule", "update", "--init", "--recursive", "-f", "--depth", "1"])
    if r.returncode != 0 and log:
        log.warn(
            f"{dest}: submodule update не прошёл — подмодули могут быть не на коммитах HEAD "
            f"({(r.stderr or '').strip()[-200:]})"
        )
    return r.returncode == 0


def ensure_repo(settings, gitlab, project: str, branch: str, log=None) -> str | None:
    """Рабочее дерево репы на ветке MR в состоянии origin — в своём клоне демона (daemon_path).
    Клона нет — локальный клон ручного чекаута (объекты жёсткими ссылками) или, если ручного нет,
    клон с GitLab; дальше fetch + checkout ветки, чистка дерева (тёплый кэш сборки между MR)."""
    live = gitlab.live  # боевой GitlabLive; FakeGitlab и тестовые заглушки — git не трогаем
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
        apply_skips(settings, project, dest)  # до первого checkout: LFS и подмодули не тянутся с самого начала
    elif not _is_own(dest):
        # 26.11 (ревью сессий ADAS-55322): в .orc лежал ручной partial-клон с незапушенными коммитами человека —
        # демон делал `checkout -- .` и `checkout -f -B` поверх. Не свой клон — не чистим и не переключаем.
        if log:
            log.warn(
                f"{project}: {dest} — не клон демона (нет метки и git-автора демона) — не трогаю; "
                "перенеси свою работу оттуда или удали каталог, демон склонирует свой"
            )
        return None
    # чистое дерево (ДО кодера): сносим правки рабочего дерева и build, фетчим и переключаемся на ветку
    # MR в состоянии origin (локальное затирается, клон — только демона).
    _sanitize_git(dest, log)
    apply_skips(settings, project, dest)  # и существующим клонам: настройку могли добавить позже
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
        sync_submodules(dest, gitlab, log)
    return dest


def fresh_worktree(settings, gitlab, project: str, base: str, new_branch: str, log=None) -> str | None:
    """Клон target-репо на дефолтной ветке + НОВАЯ ветка — для кросс-репо правки (task.work)."""
    live = gitlab.live  # боевой GitlabLive; FakeGitlab и тестовые заглушки — git не трогаем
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
