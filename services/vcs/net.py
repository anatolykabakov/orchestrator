"""Сеть git: HTTPS+PAT на команду (insteadOf), push ветки, повтор при сетевых ошибках."""

from __future__ import annotations

import re

from orchestrator.services.vcs.run import _run


def git_authurl(gitlab, project: str) -> str | None:
    """HTTPS+PAT-remote для git-операций из контейнера. origin постоянных чекаутов — SSH
    (`git@gitlab.int`), а контейнер SSH не умеет (nc/ключей нет); fetch/rebase/push через
    origin падали молча. Отдаём эфемерный URL (PAT в конфиг чекаута НЕ пишем)."""
    if getattr(gitlab, "live", False):  # боевой GitlabLive (у заглушек host/token — не настоящие)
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
    r = _masked(_run(args))
    if r.returncode == 0 or not _NET_ERR.search(r.stderr or ""):
        return r
    host = host or next((m.group(1) for a in args for m in [_HOST.search(a)] if m), "")
    if not host:
        return r
    if log:
        err = (r.stderr or "").strip().splitlines()[-1]
        log.warn(f"{what or 'git'}: сеть через прокси упала ({err[:140]}) — повтор напрямую")
    return _masked(_run([args[0], "-c", f"http.https://{host}/.proxy=", "-c", "http.proxy=", *args[1:]]))


def _masked(r):
    """PAT из URL (https://oauth2:<PAT>@…) в выводе git — звёздочками: вывод идёт в лог, модели и людям (ревью
    28.11: ошибки push писались в лог как есть, защищало только то, что git сам прячет пароль в URL)."""
    for attr in ("stdout", "stderr"):
        v = getattr(r, attr, None)
        if isinstance(v, str) and "oauth2:" in v:
            setattr(r, attr, re.sub(r"oauth2:[^@\s]+@", "oauth2:***@", v))
    return r


def _git_net(auth: list[str], gitlab, args: list[str], log=None, what: str = ""):
    return git_net(["git", *auth, *args], gitlab.host(), log, what)
