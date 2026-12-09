"""git_read: только чтение в чекаутах workspace (запрет флагов записи), догрузка недостающих ревизий."""

from __future__ import annotations

import os
from orchestrator import paths
from orchestrator.core.services.vcs.repo import git as run_git
from orchestrator.core.mcp.gitlab_tools import common as C
from orchestrator.core.mcp.gitlab_tools.common import _STR

_GIT_READ = {
    "tag",  # 25.11 (ревью сессий ADAS-55322): только список — см. _git_read
    "log",
    "show",
    "diff",
    "blame",
    "status",
    "grep",
    "ls-files",
    "ls-tree",
    "rev-parse",
    "merge-base",
    "describe",
    "rev-list",
    "branch",
    "cat-file",
    "shortlog",
}


_GIT_BAD = (
    "--output",
    "--exec",
    "--upload-pack",
    "--receive-pack",
    "--ext-diff",
    "-D",
    "-d",
    "-m",
    "-M",
    "--delete",
    "--move",
    "--set-upstream",
    "--edit-description",
    "--force",
    # 26.11 (ревью): чтение файлов вне репы и запуск программ — `diff/grep --no-index <любой файл>`,
    # `blame --contents <файл>`, `grep -O<команда>` (пейджер = произвольная команда)
    "--no-index",
    "--contents",
    "--open-files-in-pager",
)


# branch — только список (без позиционных аргументов: `branch x`, `branch -f x y` пишут ветки)
_BRANCH_LIST = {
    "-a",
    "--all",
    "-r",
    "--remotes",
    "-l",
    "--list",
    "-v",
    "-vv",
    "--verbose",
    "--show-current",
    "--no-color",
    "--color=never",
}


_BRANCH_VAL = ("--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--sort", "--format")


def _git_args_bad(args: list[str]) -> str:
    """Причина отказа для аргументов git_read или ''."""
    if any(x == b or x.startswith(b + "=") for x in args[1:] for b in _GIT_BAD):
        return "флаг записи/запуска программ/чтения вне репы запрещён"
    if args[0] == "grep" and any(
        x.startswith("-O") or (x.startswith("-") and not x.startswith("--") and "O" in x) for x in args[1:]
    ):
        return "grep -O (пейджер — запуск программы) запрещён"
    if args[0] == "branch":
        listing, take = False, False
        for x in args[1:]:
            if take:
                take = False
                continue
            if x in _BRANCH_LIST:
                listing = listing or x in ("-l", "--list")
            elif x in _BRANCH_VAL[:5]:
                take = True
            elif x.startswith(tuple(v + "=" for v in _BRANCH_VAL)):
                pass
            elif listing and not x.startswith("-"):
                pass  # шаблон после --list
            else:
                return "branch — только список: branch [-a|-r] [--list <шаблон>] [--contains <rev>] [--show-current]"
    return ""


def _git_read(a):
    """git на чтение в чекауте репы из workspace: подкоманда — из белого списка, флаги записи — нет."""
    import shlex
    import subprocess

    repo = (a.get("repo") or "").strip().strip("/")
    ws = os.path.realpath(os.path.expanduser(os.environ.get("ORC_WORKSPACE", "~/atom")))
    path = os.path.realpath(os.path.join(ws, repo))
    if not repo or not path.startswith(ws + os.sep) or not os.path.isdir(os.path.join(path, ".git")):
        return f"ERROR: {repo!r} — не чекаут репы в {ws}"
    args = shlex.split(a.get("args") or "")
    if not args or args[0] not in _GIT_READ:
        return f"ERROR: подкоманда {args[:1]} не из {sorted(_GIT_READ)}"
    bad = _git_args_bad(args)
    if bad:
        return f"ERROR: {bad}"
    if args[0] == "tag" and (
        any(x in ("-d", "--delete", "-a", "-s", "-u", "-f", "--force", "-m", "-F") for x in args[1:])
        or not any(
            x in ("-l", "--list", "--contains", "--points-at", "--merged")
            or x.startswith(("--contains=", "--points-at=", "--merged="))
            for x in args[1:]
        )
    ):
        return (
            "ERROR: tag — только список: tag -l '<шаблон>' [--sort=-v:refname] | --contains <rev> | --points-at <rev>"
        )
    _refresh_remote(path)
    r = run_git(path, "--no-pager", *args, timeout=60)
    if r.returncode and _MISSING_REV.search(r.stderr or "") and _fetch_missing(path, args):
        r = run_git(path, "--no-pager", *args, timeout=60)
    out = (r.stdout or "") + (f"\n[stderr] {r.stderr[-500:]}" if r.returncode else "") or "(пусто)"
    cap = int(a.get("max_chars") or GIT_READ_CAP)
    if len(out) > cap:  # 21.11 ADAS-55323: один git_read — 59 тыс. знаков в контекст локальной модели
        out = (
            out[:cap] + f"\n… обрезано: {len(out)} знаков, показано {cap}. Сузь запрос: путь (-- файл), -n N, --stat, "
            "--name-only, show <ref>:<файл> с диапазоном строк через read; весь вывод — max_chars"
        )
    return out


GIT_READ_CAP = 12000


_MISSING_REV = __import__("re").compile(r"unknown revision|Not a valid object name|bad object|bad revision")


REFRESH_S = 120  # просьбу «тег выпустил — продолжай» пишут сразу после тега


def _refresh_remote(path: str) -> None:
    """origin/* в чекауте — не старше REFRESH_S: `git fetch origin` (с тегами) раз в 2 мин на репу. Трогает только
    ссылки удалённых веток (рабочее дерево и локальные ветки — нет). Сеть упала — читаем что есть."""
    import time

    stamp = os.path.join(path, ".git", "orc-last-fetch")
    try:
        if time.time() - os.path.getmtime(stamp) < REFRESH_S:
            return
    except OSError:
        pass
    import subprocess

    from orchestrator.core.services.vcs.repo import RepoBusy, git_net, repo_lock

    # без --force: в ручном чекауте владельца локальные теги не перезаписываем (ревью кода, S3); в клоне демона
    # (.orc/*) — под тем же flock, что джобы: fetch не лезет посреди чужого checkout/rebase, занято — читаем что есть
    cmd = ["git", "-C", path, "fetch", "-q", "--tags", "origin"]
    if os.sep + ".orc" + os.sep in path + os.sep:
        url = run_git(path, "remote", "get-url", "origin").stdout
        m = __import__("re").search(r"[:/]((?:[\w.-]+/)+[\w.-]+?)(?:\.git)?\s*$", url)
        locks = os.path.join(paths.ROOT, "var", "locks")
        try:
            with repo_lock(locks, m.group(1) if m else os.path.basename(path), wait=False):
                git_net(cmd)
        except RepoBusy:
            return
    else:
        git_net(cmd)  # теги — для describe/бампа пинов
    try:
        with open(stamp, "w"):
            pass
    except OSError:
        pass


def _fetch_missing(path: str, args: list[str]) -> bool:
    """Коммиты, которых нет в чекауте (пины пакетов `…-g<hash>@atom/mr-*` собраны из merge-ref MR —
    в ветках их нет): короткий хеш → полный через API GitLab → `git fetch <url> <sha>`. → догрузили ли."""
    import re
    import subprocess

    from orchestrator.core.services.vcs.repo import git_authurl

    url = run_git(path, "remote", "get-url", "origin").stdout
    m = re.search(r"[:/]((?:[\w.-]+/)+[\w.-]+?)(?:\.git)?\s*$", url)
    if not m:
        return False
    project, gl = m.group(1), C._gl()
    shas = []
    for tok in args[1:]:
        for h in re.findall(r"(?<![\w/])([0-9a-f]{7,40})(?![\w])", tok):
            if run_git(path, "cat-file", "-e", h + "^{commit}").returncode:
                try:
                    c = gl.cli.json("GET", f"/api/v4/projects/{gl._enc(project)}/repository/commits/{h}")
                    shas.append(c["id"])
                except Exception:  # noqa: BLE001 — не коммит этого проекта
                    continue
    if not shas:
        return False
    remote = git_authurl(gl, project) or "origin"
    # git_net, а не run_git(timeout=…): TimeoutExpired нёс в тексте командную строку с PAT, и server.py отдавал её
    # модели (ревью 28.11); у git_net — граница по времени без исключения и окружение без паролей
    from orchestrator.core.services.vcs.net import git_net

    r = git_net(["git", "-C", path, "fetch", "-q", "--no-tags", remote, *shas], what="git_read fetch")
    return r.returncode == 0


TOOLS = {
    "git_read": (
        {"repo": _STR, "args": _STR, "max_chars": _STR},
        ["repo", "args"],
        "git на чтение в локальном чекауте репы (repo — каталог в workspace, напр. local_map_builder): "
        "args — «log -5 --oneline», «show HEAD:path», «diff master...HEAD -- path», «blame -L 10,20 f». "
        "Вывод обрезается до 12 тыс. знаков (max_chars — больше): сужай путём, -n, --stat.",
        _git_read,
    ),
}
