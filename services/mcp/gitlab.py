#!/usr/bin/env python3
"""stdio-MCP с нашими GitLab/Jira-примитивами для opencode-агентов.

opencode нативно читает/грепает только локальный чекаут. Эти тулзы дают то, чего ему не
достать: статус/трейс CI, дифф/мета MR и — главное — чтение кода ЗАВИСИМОСТИ в ПРАВИЛЬНОЙ
версии (gitlab_file/gitlab_grep по точному ref), а не dev-чекаута соседней репы.

Запуск (регистрируется в opencode): python3 orchestrator/services/mcp_gitlab.py
Протокол: JSON-RPC 2.0, newline-delimited (initialize / tools/list / tools/call).
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.expanduser("~/atom"))  # чтобы импортировать orchestrator вне cwd

from orchestrator.services import identity  # noqa: E402
from orchestrator import paths  # noqa: E402


_OUT = __import__("threading").Lock()


def _send(msg):
    with _OUT:  # ответы из потоков пула — строка JSON целиком
        sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
        sys.stdout.flush()


_GL = None
_JIRA = None


def _gl():
    global _GL
    if _GL is None:
        from orchestrator.services import GitlabLive

        _GL = GitlabLive()
    return _GL


def _facts():
    from orchestrator.services import facts

    return facts


def _load_secrets() -> None:
    """Пароли — не из окружения opencode (оттуда их убрали, services/engines/opencode._env), а из config/secrets.env:
    MCP — отдельный процесс, модели файл закрыт правами агентов (deploy/opencode-agents.json)."""
    path = os.path.join(paths.ROOT, "config", "secrets.env")
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                k, sep, v = ln.strip().partition("=")
                if sep and k and not k.startswith("#") and k not in os.environ:
                    os.environ[k] = v.strip().strip('"').strip("'")
    except OSError:
        pass


def _jira():
    global _JIRA
    if _JIRA is None:
        from orchestrator.services import JiraLive

        _load_secrets()

        _JIRA = JiraLive()
    return _JIRA


# --- тулзы: имя → (схема, обработчик) -------------------------------------
def _ci_health(a):
    ci = _gl().ci(a["mr"])
    return f"status={ci.get('status')} kind={ci.get('kind')} " f"failed_jobs={ci.get('failed', [])}"


def _ci_trace(a):
    """Ошибки упавшей джобы — с её именем и стадией; мало строк — ещё хвост трейса без таймстемпов. Аудит сессий
    21.11: от трейса оставались «Internal error: 73» и «exit code 8» без имени джобы — ход занял 73 вызова."""
    import re as _re

    from orchestrator.services.gitlab_api.live import trace_errors

    gl = _gl()
    if not hasattr(gl, "failed_trace"):
        return trace_errors(gl.trace(a["mr"]) or "") or "(трейс пуст)"
    why: dict = {}
    try:
        job, raw = gl.failed_trace(a["mr"], str(a.get("job") or ""), why)
    except TypeError:  # фейк/старый клиент без job/why
        job, raw = gl.failed_trace(a["mr"])
    if not raw:
        return f"(трейса нет: {why.get('reason') or 'упавших джоб нет или трейс пуст'})"
    errs = trace_errors(raw) or ""
    head = f"джоба {job.get('name', '?')} (стадия {job.get('stage', '?')}, id {job.get('id')})"
    if _re.search(r"\*\*\*(Failed|Exception|Timeout)|tests failed out of", raw) and hasattr(gl, "job_artifact"):
        # трейс тестовой джобы — только сводка ctest; подробности упавших тестов — в артефакте полного лога
        from orchestrator.agents.task import red_excerpt
        from orchestrator.services import identity as _id

        for path in _id.settings().get("ci.test_logs", ["out/tests/full_ctest.log"]) or []:
            log = gl.job_artifact(a["mr"], job.get("id"), path)
            if log:
                errs += f"\n\n— упавшие тесты из артефакта {path} —\n{red_excerpt(log)}"
                break
    if len(errs.splitlines()) < 8:
        tail = [
            _re.sub(r"^\S*\d{4}-\d\d-\d\dT[\d:.]+Z \S+\s*", "", ln)
            for ln in raw.splitlines()[-40:]
            if ln.strip() and "section_" not in ln
        ]
        errs = (errs + "\n\n— хвост трейса —\n" + "\n".join(tail)).strip()
    return f"{head}\n{errs}"


_NOISE = __import__("re").compile(
    r"(^|/)(tests?|testing|docs?|doc)/|\.lock$|(^|/)conan\.lock$|package-lock\.json$|\.md$|_test\.|/test_"
)
MR_DIFF_CAP = 12000  # 22.11: 30 тыс. — крупнейший вброс в контекст (ревью сессий lmb!151); как git_read
MR_DIFF_SOFT = 6000  # больше без path — список файлов + влезающие целиком
GREP_CHARS = 6000  # ответ gitlab_grep — по знакам, не по числу совпадений (26.11: 8 и 16 тыс. на вызов)


def _cap_lines(lines: list[str], budget: int = GREP_CHARS) -> str:
    out, used = [], 0
    for i, ln in enumerate(lines):
        if out and used + len(ln) > budget:
            return "\n".join(out) + f"\n… ещё {len(lines) - i} совпадений не показано — сузь query, path или ref"
        out.append(ln)
        used += len(ln) + 1
    return "\n".join(out)


def _mr_diff(a):
    """Дифф MR: stat=1 — список файлов с числом строк; path — только файлы, где путь содержит подстроку; по
    умолчанию без tests/docs/lock (они перечислены внизу, all=1 — целиком). Аудит сессий 21.11: дифф на 41 тыс. —
    тесты 14, доки 13, lock 2; 52% вызовов mr_diff повторяли уже полученное целиком."""
    gl = _gl()
    ch = gl.changes(a["mr"]) if hasattr(gl, "changes") else None
    if ch is None:
        return gl.diff(a["mr"]) or "(дифф пуст)"

    def size(c):
        lines = (c.get("diff") or "").splitlines()
        return sum(1 for x in lines if x.startswith("+")), sum(1 for x in lines if x.startswith("-"))

    if str(a.get("stat") or "").lower() in ("1", "true", "да"):
        rows = [f"{c['new_path']}  +{size(c)[0]} -{size(c)[1]}" for c in ch]
        return "\n".join(rows) or "(дифф пуст)"
    want = str(a.get("path") or "").strip()
    full = str(a.get("all") or "").lower() in ("1", "true", "да")
    shown, skipped = [], []
    for c in ch:
        p = c.get("new_path") or c.get("old_path") or ""
        if want and want not in p:
            continue
        if not want and not full and _NOISE.search(p):
            skipped.append(f"{p} (+{size(c)[0]} -{size(c)[1]})")
            continue
        shown.append(f"--- {c['old_path']}\n+++ {c['new_path']}\n{c.get('diff', '')}")
    out = "\n".join(shown) or "(нет файлов под фильтр)"
    if not want and len(out) > MR_DIFF_SOFT:
        # 26.11 (ревью сессий 25.11, 55323): дифф двух MR без path — 14,7 тыс., потом те же файлы по одному ещё
        # 15 тыс. Большой дифф: список всех файлов + целиком те, что влезают; остальное — path=<файл>
        rows, fit, used = [], [], 0
        for s in shown:
            head = s.split("\n", 2)[1][4:]
            rows.append(f"{head}  ({len(s)} зн.)")
            if used + len(s) <= MR_DIFF_SOFT:
                fit.append(s)
                used += len(s)
        out = (
            f"дифф {len(out)} знаков — файлы ({len(shown)}):\n" + "\n".join(rows)
            + ("\n\nцеликом (влезли):\n" + "\n".join(fit) if fit else "")
            + "\n\nостальные — mr_diff path=<файл> (подстрока пути)"
        )
    if len(out) > MR_DIFF_CAP:
        out = out[:MR_DIFF_CAP] + f"\n… обрезано ({len(out)} знаков): сузь path=<файл> или stat=1"
    if skipped:
        out += "\n\n[не показаны (tests/docs/lock) — path=<файл> или all=1: " + "; ".join(skipped[:30]) + "]"
    return out


def _gitlab_file(a):
    kw = {"max_chars": int(a["max_chars"])} if str(a.get("max_chars") or "").isdigit() else {}
    return _gl().file(
        a["project"], a["path"], a.get("ref") or "HEAD", int(a.get("start") or 1), int(a.get("end") or 0), **kw
    )


GROUP_GREP_S = 120  # поиск по группе — не дольше, дальше частичный ответ с подсказкой сузить


def _gitlab_grep(a):
    if a.get("group") and not a.get("project"):
        st: dict = {}
        hits = _gl().group_grep(a["group"], a["query"], int(a.get("limit") or 300), budget_s=GROUP_GREP_S, stats=st)
        text = _cap_lines([f"{pr} {p}:{ln}: {t[:300]}" for pr, p, ln, t in hits]) or "нет совпадений"
        if st.get("scanned", 0) < st.get("total", 0):
            text += (
                f"\n(просмотрено {st['scanned']} из {st['total']} реп за {st['seconds']} с — дальше не ищу: сузь группу "
                "(adas/mw/adcu/sw, adas/software/…) или найди репу через gitlab_projects / aw_publishers и ищи по project)"
            )
        return text
    hits = _gl().grep(a["project"], a["query"], a.get("ref"), int(a.get("limit") or 100))
    return _cap_lines([f"{p}:{ln}: {t[:400]}" for p, ln, t in hits]) or "нет совпадений"


def _aw_publishers(a):
    from orchestrator.services.aw import inventory as inv

    rep = inv.load()
    if not rep:
        return "отчёта нет: python3 -m orchestrator.services.aw.inventory adas (скан всех реп, минуты)"
    text = inv.render(rep, only_legacy=str(a.get("all", "")).lower() not in ("1", "true", "да"))
    q = str(a.get("filter") or "").strip().lower()
    if q:
        head, rows = text.split("\n")[:2], text.split("\n")[2:]
        text = "\n".join(head + [r for r in rows if q in r.lower()])
    return text


def _gitlab_projects(a):
    """22.11 (ревью сессий): список группы без фильтра — до 18 тыс. знаков; filter — подстрока пути, ≤ 100 строк."""
    flt = str(a.get("filter") or "").lower()
    names = _gl().group_projects(a["group"], search=flt)
    if not names:
        return f"в {a['group']} нет проектов с «{flt}»" if flt else "проектов нет (или нет доступа к группе)"
    hit = [n for n in names if flt in n.lower()] if flt else names
    out = hit[:100]
    more = f"\n… ещё {len(hit) - 100} — уточни filter" if len(hit) > 100 else ""
    return ("\n".join(out) + more) if hit else f"в {a['group']} нет проектов с «{flt}»"


def _gitlab_tree(a):
    files = _gl().tree(a["project"], a.get("path", ""), a.get("ref", "HEAD"))
    return "\n".join(files) or "пусто"


def _ci_job_play(a):
    """Запустить РУЧНУЮ джобу (status manual) последнего пайплайна МОЕГО MR — например conan-lock-update.
    Ревью сессий 21.11 (ADAS-55267): модель трижды искала, как пересобрать conan.lock через ручную джобу CI."""
    gl = _gl()
    mr = gl.get_mr(a["mr"]) or {}
    if not mr:
        return "MR не найден"
    if not mr.get("mine"):
        return f"{mr['id']}: не мой MR (автор {mr.get('author', '?')}) — ручные джобы запускаю только в своих"
    want = str(a.get("job") or "").strip()
    jobs = gl.jobs(mr["id"])
    manual = [j for j in jobs if j.get("status") == "manual"]
    hit = [j for j in manual if j.get("name") == want] or [j for j in manual if want and want in j.get("name", "")]
    if len(hit) != 1:
        names = ", ".join(j.get("name", "") for j in manual) or "нет"
        return f"ручная джоба «{want}» не найдена однозначно; ручные в последнем пайплайне: {names}"
    j = hit[0]
    gl.play_job(mr["id"], j["id"])
    return (
        f"запущена ручная джоба {j['name']} (стадия {j.get('stage', '?')}, id {j['id']}) в {mr['id']}; "
        "результат — ci_jobs / ci_trace, когда закончится"
    )


def _gitlab_mrs(a):
    which = a.get("which", "mine")
    mrs = _gl().review_queue() if which == "review" else _gl().open_mrs()
    # кликабельные markdown-ссылки (Mattermost их рендерит): [ref](web_url)
    return "\n".join(f"[{m['id']}]({m.get('web_url', '')}) {m.get('title', '')}" for m in mrs) or "нет MR"


def _mrs_for_ticket(a):
    mrs = _gl().mrs_for_ticket(a["ticket"])
    return (
        "\n".join(f"[{m['id']}]({m.get('web_url', '')}) ({m.get('project')}) {m.get('title', '')}" for m in mrs)
        or "нет MR"
    )


def _jira_search(a):
    rows = _jira().search(a["jql"], int(a.get("limit", 20)))
    return (
        "\n".join(
            f"[{r.get('key')}]({identity.jira_url()}/browse/{r.get('key')}): " f"{r.get('summary', '')}" for r in rows
        )
        or "ничего"
    )


def _when(ts: float) -> str:
    import datetime

    return datetime.datetime.fromtimestamp(ts).strftime("%d.%m %H:%M") if ts else "?"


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
_BRANCH_LIST = {"-a", "--all", "-r", "--remotes", "-l", "--list", "-v", "-vv", "--verbose", "--show-current",
                "--no-color", "--color=never"}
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
        or not any(x in ("-l", "--list", "--contains", "--points-at", "--merged") or
                                    x.startswith(("--contains=", "--points-at=", "--merged=")) for x in args[1:])
    ):
        return "ERROR: tag — только список: tag -l '<шаблон>' [--sort=-v:refname] | --contains <rev> | --points-at <rev>"
    _refresh_remote(path)
    r = subprocess.run(["git", "-C", path, "--no-pager", *args], capture_output=True, text=True, timeout=60)
    if r.returncode and _MISSING_REV.search(r.stderr or "") and _fetch_missing(path, args):
        r = subprocess.run(["git", "-C", path, "--no-pager", *args], capture_output=True, text=True, timeout=60)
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

    from orchestrator.services.vcs.repo import RepoBusy, git_net, repo_lock

    # без --force: в ручном чекауте владельца локальные теги не перезаписываем (ревью кода, S3); в клоне демона
    # (.orc/*) — под тем же flock, что джобы: fetch не лезет посреди чужого checkout/rebase, занято — читаем что есть
    cmd = ["git", "-C", path, "fetch", "-q", "--tags", "origin"]
    if os.sep + ".orc" + os.sep in path + os.sep:
        url = subprocess.run(["git", "-C", path, "remote", "get-url", "origin"], capture_output=True, text=True).stdout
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

    from orchestrator.services.vcs.repo import git_authurl

    url = subprocess.run(["git", "-C", path, "remote", "get-url", "origin"], capture_output=True, text=True).stdout
    m = re.search(r"[:/]((?:[\w.-]+/)+[\w.-]+?)(?:\.git)?\s*$", url)
    if not m:
        return False
    project, gl = m.group(1), _gl()
    shas = []
    for tok in args[1:]:
        for h in re.findall(r"(?<![\w/])([0-9a-f]{7,40})(?![\w])", tok):
            if subprocess.run(["git", "-C", path, "cat-file", "-e", h + "^{commit}"], capture_output=True).returncode:
                try:
                    c = gl.cli.json("GET", f"/api/v4/projects/{gl._enc(project)}/repository/commits/{h}")
                    shas.append(c["id"])
                except Exception:  # noqa: BLE001 — не коммит этого проекта
                    continue
    if not shas:
        return False
    remote = git_authurl(gl, project) or "origin"
    r = subprocess.run(
        ["git", "-C", path, "fetch", "-q", "--no-tags", remote, *shas], capture_output=True, text=True, timeout=300
    )
    return r.returncode == 0


def _mr_info(a):
    m = _gl().get_mr(a["mr"]) or {}
    if not m:
        return "MR не найден"
    return (
        f"{m['id']} · {m.get('title', '')}\n"
        f"автор {m.get('author', '')} · {m.get('branch', '')} → {m.get('target', '')} · "
        f"{'Draft' if m.get('draft') else 'Ready'} · head {m.get('sha', '')[:8]} · {m.get('web_url', '')}\n\n"
        f"ОПИСАНИЕ:\n{m.get('description') or '(пусто)'}"
    )


def _mr_discussions(a):
    """Треды MR с ответами: кто, когда, что; открыт/решён; где (файл:строка)."""
    notes = _gl().mr_notes(a["mr"])
    # 23.11 (ревью сессий): без фильтра — 22 тыс. знаков, следом повтор с open_only; по умолчанию — открытые
    if str(a.get("open_only", "true")).lower() not in ("0", "false", "no"):
        notes = [n for n in notes if not n["resolved"]]
    by_thread: dict = {}
    for n in notes:
        by_thread.setdefault(n["thread"], []).append(n)
    out = []
    for tid, ns in by_thread.items():
        head = ns[0]
        where = f" {head['path']}:{head['line']}" if head["path"] else ""
        state = "решён" if head["resolved"] else "открыт"
        out.append(f"### тред {tid[:8]}{where} — {state}")
        for n in ns:
            who = "агент" if n["agent"] else n["author"]
            body = n["text"].replace("<!-- orc:fix-comments -->", "").strip()
            out.append(f"- {_when(n['at'])} {who}: {body[:8000]}")
    return "\n".join(out) or "обсуждений нет"


# 22.11 (ревью сессий ADAS-55322): три jira_issue — 36 тыс. знаков; по умолчанию — описание до 4000 и последние
# 8 комментариев по 1500, целиком — full: true
JIRA_DESC_CAP, JIRA_LAST_COMMENTS, JIRA_COMMENT_CAP = 4000, 8, 1500


def _clip(text: str, cap: int, what: str) -> str:
    if not cap or len(text) <= cap:
        return text
    return text[:cap] + f"… [{what} обрезан: {cap} из {len(text)} знаков, целиком — full: true]"


def _jira_issue(a):
    """Тикет с описанием и комментами (автор, дата)."""
    full = str(a.get("full", "")).lower() in ("1", "true", "yes")
    it = _jira().issue(a["key"])
    out = [
        f"[{it.get('key', a['key'])}]({identity.jira_url()}/browse/{a['key']}): "
        f"{it.get('summary', '')} [{it.get('status', '')}] исполнитель: {it.get('assignee', '')}",
        _clip((it.get("description") or "").strip(), 0 if full else JIRA_DESC_CAP, "описание"),
        "## Комментарии",
    ]
    comments = it["comments"]
    if not full and len(comments) > JIRA_LAST_COMMENTS:
        out.append(f"(ранних комментариев {len(comments) - JIRA_LAST_COMMENTS} не показано — full: true)")
        comments = comments[-JIRA_LAST_COMMENTS:]
    cap = 8000 if full else JIRA_COMMENT_CAP
    out += [f"- {_when(c['at'])} {c['author']}: {_clip(c['body'], cap, 'комментарий')}" for c in comments]
    return "\n".join(out if it["comments"] else out[:-1] + ["(комментариев нет)"])


def _create_mr(a):
    return str(_gl().create_mr(a["project"], a["source"], a["target"], a.get("title", ""), a.get("description", "")))


def _orc_ctx():
    """Лёгкий контекст оркестратора для тулз возможностей: настройки демона, GitLab, ledger (путь — для локов репы,
    общих с демоном). Лог молчит — stdout занят протоколом MCP."""
    from types import SimpleNamespace

    from orchestrator.services.mcp.orc_state import ledger_path

    quiet = SimpleNamespace(info=lambda *a, **k: None, warn=lambda *a, **k: None, debug=lambda *a, **k: None)
    return SimpleNamespace(
        settings=identity.settings(),
        services=SimpleNamespace(gitlab=_gl(), git=None, jira=None, mattermost=None),
        log=quiet,
        ledger=SimpleNamespace(path=ledger_path()),
        dry_run=True,
    )


def _ride_branch(a):
    from orchestrator.agents.inbox import ride_pin

    branch = ride_pin.branch_of(a.get("branch", ""))
    if not branch:
        return "нужна накатная ветка adcu: test/Г.Н.N или temp/…"
    return ride_pin.facts(_orc_ctx(), branch) or f"ветки {branch} в adcu нет (или fetch упал)"


def _netbird(a):
    """26.11: VPN слетел — ссылку на вход давал только сторож на хосте (а он не был установлен), человек шёл в
    терминал с sudo. Теперь ссылку отдаёт чат (qwen в MM, opencode): services/integrations/netbird."""
    from orchestrator.services.integrations import netbird

    wait = min(300.0, float(a.get("wait") or 0)) if str(a.get("wait") or "0").replace(".", "", 1).isdigit() else 0.0
    return netbird.render(netbird.check(wait))


def _build_check(a):
    """Сборка и тесты системой репы (тот же verify, что гейт перед push) в клоне демона — в ходе починки модель
    видит свежий результат сама, без отдельного хода (21.11 ADAS-55324: единственный ход ушёл на ошибку
    компиляции, упавший тест модель так и не увидела). Только клоны демона (.orc/…), ничего не коммитит."""
    import re
    import subprocess

    from orchestrator.agents.task import red_excerpt
    from orchestrator.services.vcs.repo import build_ok, last_build_log, last_build_log_path, red_reason

    path = os.path.realpath(os.path.expanduser(a.get("path", "")))
    if "/.orc/" not in path + "/" or not os.path.isdir(os.path.join(path, ".git")):
        return "path — клон демона с правкой (…/.orc/<репа>), как в задании; ручные чекауты не собираю"
    url = subprocess.run(["git", "-C", path, "remote", "get-url", "origin"], capture_output=True, text=True).stdout
    m = re.search(r"[:/]((?:[\w.-]+/)+[\w.-]+?)(?:\.git)?\s*$", url.strip())
    if not m:
        return f"не понял репу по origin {url.strip()!r}"
    project = m.group(1).split("gitlab.int.e-kama.com/")[-1]
    quiet = type("Q", (), {"info": lambda *x, **k: None, "warn": lambda *x, **k: None})()
    if build_ok(identity.settings(), project, path, quiet, require=True):
        return f"{project}: сборка и тесты зелёные"
    text = last_build_log(project)
    # 26.11 (ревью сессий 25.11, 55515): выдержка 12 тыс. знаков, потом тот же лог grep/read ещё раз. Сначала —
    # список упавших тестов, выдержка — до 5 тыс. (ошибки компиляции идут первыми), остальное — в полном логе
    failed = list(dict.fromkeys(re.findall(r"\[  FAILED  \] (\S+)", text)))
    excerpt = red_excerpt(text)
    if len(excerpt) > 5000:
        excerpt = excerpt[:5000] + "\n… выдержка обрезана — дальше в полном логе"
    return (
        f"{project}: КРАСНАЯ — {red_reason(text) or 'см. лог'}\n"
        + (f"упали тесты: {', '.join(failed[:20])}\n" if failed else "")
        + f"полный лог: {last_build_log_path(project)} (читай read/grep диапазонами)\n\n{excerpt}"
    )


def _aw_src(ref: str):
    from orchestrator.services.aw import migration as aw_migration

    return aw_migration.fetch(_orc_ctx(), ref or "master")


def _aw_passport(a):
    from orchestrator.services.aw import migration as aw_migration

    src = _aw_src(a.get("ref", ""))
    if not src:
        return "не получил adcu на этом ref (нет клона демона или fetch упал)"
    p = aw_migration.passport(src, a.get("node", ""))
    return (
        aw_migration.render_passport(p) if p else f"ноды «{a.get('node')}» в atom_app нет (имя, ключ конфига или класс)"
    )


def _aw_status(a):
    from orchestrator.services.aw import migration as aw_migration

    src = _aw_src(a.get("ref", ""))
    if not src:
        return "не получил adcu на этом ref (нет клона демона или fetch упал)"
    rows = aw_migration.status(src.show(aw_migration.MAIN))
    try:
        epics = _jira().search('project = ADAS AND labels = "aw-node-migration" AND issuetype = Epic', limit=100)
    except Exception:  # noqa: BLE001 — без Jira статус всё равно полезен
        epics = []
    return aw_migration.render_status(rows, src.sha(), aw_migration.epic_map(rows, epics))


_STR = {"type": "string"}
# 26.11 (проверка ревью сессий 25.11): gitlab_file({start: 262}) отклонялся валидатором opencode «start: Expected
# string» — модель тратила шаг на повтор со строкой (!130, 55322). Номер строки — числом или строкой.
_NUM = {"anyOf": [{"type": "integer"}, {"type": "string"}]}
TOOLS = {
    "ci_health": (
        {"mr": _STR},
        ["mr"],
        "Статус CI для MR (group/proj!iid): status/kind/failed_jobs.",
        _ci_health,
    ),
    "ci_trace": (
        {"mr": _STR, "job": _STR},
        ["mr"],
        "Лог упавшей джобы MR (отфильтрованные ошибки, упавшие тесты). job — имя или id упавшей джобы (по умолчанию "
        "первая упавшая); пусто — пишет почему (нет пайплайна / нет упавших / трейс пуст).",
        _ci_trace,
    ),
    "mr_diff": (
        {"mr": _STR, "path": _STR, "stat": _STR, "all": _STR},
        ["mr"],
        "Дифф MR — что ИМЕННО изменил этот MR (вкл. бампы пинов). stat=1 — сначала список файлов (+/− строк); "
        "path=<подстрока пути> — только эти файлы; по умолчанию без tests/docs/lock (перечислены внизу), all=1 — всё. "
        "Без path и больше ~6 тыс. знаков — список файлов и целиком те, что влезли; остальные — path=.",
        _mr_diff,
    ),
    "gitlab_file": (
        {"project": _STR, "path": _STR, "ref": _STR, "start": _NUM, "end": _NUM, "max_chars": _NUM},
        ["project", "path"],
        "Прочитать файл любой репы в ТОЧНОЙ версии (ref), с номерами строк. Окно ~11 тыс. знаков: в первой строке "
        "ответа — какие строки показаны и start для продолжения; нужен участок — start/end (найди строку gitlab_grep). "
        "Показанное не запрашивай снова.",
        _gitlab_file,
    ),
    "gitlab_grep": (
        {"project": _STR, "group": _STR, "query": _STR, "ref": _STR, "limit": _STR},
        ["query"],
        "Поиск по коду (по ключевым словам, не regex), до limit совпадений: project — одна репа на ref; "
        "group вместо project — все репы группы с подгруппами (дефолтные ветки), напр. "
        "adas/software/feature_implementation — функции. По группе — не дольше 2 мин (сотни реп): узкая подгруппа "
        "или сначала найди репу (gitlab_projects, aw_publishers) и ищи по project. Ответ — до ~6 тыс. знаков "
        "(файл:строка: текст), дальше «ещё N» — сузь query.",
        _gitlab_grep,
    ),
    "aw_publishers": (
        {"filter": _STR, "all": _STR},
        [],
        "Инвентарь паблишеров AppWare по ВСЕМ репам adas (скан кода, не поиск по одной репе): где легаси "
        "CreatePublisher (нетипизированный, Publish(std::string)) в рабочем коде, сколько уже CreateTypedPublisher, "
        "Protocol::MQTT, AccessibleMqttPublish, где (файл:строка). filter — подстрока пути репы; all=1 — и без легаси.",
        _aw_publishers,
    ),
    "gitlab_projects": (
        {"group": _STR, "filter": _STR},
        ["group"],
        "Репы группы GitLab с подгруппами (напр. adas/software, adas/software/feature_implementation): полные пути "
        "проектов; filter — подстрока пути (navigation → adas/software/navigation/navigation). Не больше 100 строк.",
        _gitlab_projects,
    ),
    "gitlab_tree": (
        {"project": _STR, "path": _STR, "ref": _STR},
        ["project"],
        "Список файлов репы на ref (рекурсивно, опц. под каталогом path).",
        _gitlab_tree,
    ),
    "gitlab_mrs": ({"which": _STR}, [], "Мои открытые MR (which=mine|review).", _gitlab_mrs),
    "mrs_for_ticket": (
        {"ticket": _STR},
        ["ticket"],
        "MR задачи ADAS-NNNNN по всем репам.",
        _mrs_for_ticket,
    ),
    "netbird": (
        {"wait": _NUM},
        [],
        "Корп-VPN NetBird (доступ к GitLab/Jira): статус; не подключён — сам запускает вход и возвращает "
        "SSO-ссылку — отдай её человеку дословно (он открывает, входит atom.team + 2ФА, сеть поднимается сама). "
        "wait=N — подождать подключения до N секунд (≤300) после того, как человек вошёл.",
        _netbird,
    ),
    "build_check": (
        {"path": _STR},
        ["path"],
        "Собрать и прогнать тесты системой репы (тот же verify, что гейт перед push) в клоне демона path "
        "(…/.orc/<репа>) с твоей правкой: зелёная или что упало + путь к полному логу. Долго (минуты) — "
        "только после правки, чтобы проверить её; ничего не коммитит.",
        _build_check,
    ),
    "git_read": (
        {"repo": _STR, "args": _STR, "max_chars": _STR},
        ["repo", "args"],
        "git на чтение в локальном чекауте репы (repo — каталог в workspace, напр. local_map_builder): "
        "args — «log -5 --oneline», «show HEAD:path», «diff master...HEAD -- path», «blame -L 10,20 f». "
        "Вывод обрезается до 12 тыс. знаков (max_chars — больше): сужай путём, -n, --stat.",
        _git_read,
    ),
    "mr_info": (
        {"mr": _STR},
        ["mr"],
        "MR целиком: заголовок, описание, ветки, Draft/Ready, автор, head.",
        _mr_info,
    ),
    "mr_discussions": (
        {"mr": _STR, "open_only": _STR},
        ["mr"],
        "Треды обсуждения MR с ответами (кто/когда/что, файл:строка, открыт/решён). По умолчанию только "
        "открытые; open_only=false — все, включая решённые.",
        _mr_discussions,
    ),
    "jira_issue": (
        {"key": _STR, "full": _STR},
        ["key"],
        "Тикет Jira: статус, исполнитель, описание (до 4000 знаков) и последние 8 комментариев (по 1500); "
        "full: true — всё целиком.",
        _jira_issue,
    ),
    "jira_search": (
        {"jql": _STR, "limit": _STR},
        ["jql"],
        "Поиск задач Jira по JQL.",
        _jira_search,
    ),
    "build_contents": (
        {"ref": _STR},
        ["ref"],
        "Что в сборке прошивки adcu_soc_sw: коммит, ветки и теги с ним, версии ВСЕХ пакетов (conan.lock), коммит "
        "аддона. ref — бэг BAG_… (версия на момент записи), коммит, ветка, тег, номер/URL пайплайна или джобы "
        "прошивки. На «есть ли X в сборке / какая версия LMB на машине / на чём катали» — это.",
        lambda a: _facts().build_contents(_gl(), a["ref"]),
    ),
    "where_fix": (
        {"ref": _STR},
        ["ref"],
        "Где фикс: тикет ADAS-N или MR → по каждому смерженному MR первый тег пакета с фиксом и есть ли он в "
        "adcu master и в свежих ветках заездов/наката (temp/da_*, test/*). На «доехал ли фикс до машины / в "
        "какой версии / можно ли катать».",
        lambda a: _facts().where_fix(_gl(), a["ref"], _jira()),
    ),
    "config_at": (
        {"ref": _STR},
        ["ref"],
        "Какие ноды включены в сборке (node_run_config): у бэга — фактический на момент записи, иначе из аддона "
        "на коммите прошивки. ref — как у build_contents.",
        lambda a: _facts().config_at(_gl(), a["ref"]),
    ),
    "config_diff": (
        {"a": _STR, "b": _STR},
        ["a", "b"],
        "Разница двух сборок: версии пакетов, ноды, файлы конфигов аддона. На «чем отличается сборка A от B / "
        "что поменялось между заездами».",
        lambda a: _facts().config_diff(_gl(), a["a"], a["b"]),
    ),
    "increment": (
        {"from_ref": _STR, "to_ref": _STR, "packages": _STR},
        ["from_ref", "to_ref"],
        "Что едет в сборке to_ref по сравнению с from_ref (ветки наката test/…, temp/da_*, master, бэги, пайплайны): "
        "пакеты с другой версией и смерженные MR в репо пакета между версиями. packages — только эти (через "
        "запятую, например local_map_builder,navigation). Для инкремента в «Сборку на накат» и changelog: факты "
        "отсюда, текст 1–2 предложения — твой.",
        lambda a: _facts().increment(_gl(), a["from_ref"], a["to_ref"], a.get("packages") or ""),
    ),
    "ci_jobs": (
        {"mr": _STR},
        ["mr"],
        "CI MR по стадиям и джобам (статус, длительность, ссылки на упавшие/ручные), мержабельность, апрувы.",
        lambda a: _facts().ci_jobs(_gl(), a["mr"]),
    ),
    "ci_job_play": (
        {"mr": _STR, "job": _STR},
        ["mr", "job"],
        "Запустить РУЧНУЮ джобу CI (status manual) последнего пайплайна моего MR — например conan-lock-update "
        "(перегенерация conan.lock). Только мои MR и только ручные джобы; имя — как в ci_jobs.",
        _ci_job_play,
    ),
    "my_mrs": (
        {},
        [],
        "Мои открытые MR одним списком: что мешает мержу (апрув, CI, треды, конфликт, черновик), дата обновления.",
        lambda a: _facts().my_mrs(_gl()),
    ),
    "orc_status": (
        {"ticket": _STR},
        [],
        "Что оркестратор знает и делает по задачам — из его ledger, фактами. С ticket (ADAS-N): план демона и "
        "шаги, MR и сколько смержено, ревью задачи (пробелы), выводы анализа (чего нет, противоречия), очередь "
        "work и последние действия демона по тикету. Без ticket: мои тикеты одной строкой каждый, вопросы, "
        "ждущие команды владельца (закрой / в ревью / прими уроки), последние сбои джоб. Отвечая на «что по "
        "задаче / что ждёт меня / что сделал демон», бери это, а не память.",
        lambda a: __import__("orchestrator.services.mcp.orc_state", fromlist=["status"]).status(a.get("ticket") or ""),
    ),
    "orc_queue": (
        {},
        [],
        "Чем занят демон: задания work (идут и в очереди), джобы, которые идут сейчас, и последний прогон "
        "каждой джобы со статусом.",
        lambda a: __import__("orchestrator.services.mcp.orc_state", fromlist=["queue"]).queue(),
    ),
    "ride_branch": (
        {"branch": _STR},
        ["branch"],
        "Накатная ветка adcu (test/… | temp/…) фактами: коммиты против master в обе стороны (что едет, что из master "
        "не едет), пины conanfile против master и прошлого наката, открытые MR в ветку с конфликтом. «Что в ветке / "
        "чем отличается» — отсюда, не руками.",
        _ride_branch,
    ),
    "aw_status": (
        {"ref": _STR},
        [],
        "AW-миграция atom_app (adcu, ROADMAP ADAS-52330) кодом: все ноды — мигрирована / с хвостами (AW-нода, но "
        "легаси-цикл ещё вызывает её вручную) / легаси, сколько ручных вызовов, эпик и его статус, расхождения "
        "«эпик закрыт, а гейт красный». ref: master (по умолчанию), «!N» — MR, ветка. «Что по AW-миграции» — отсюда.",
        _aw_status,
    ),
    "aw_node_passport": (
        {"node": _STR, "ref": _STR},
        ["node"],
        "Паспорт ноды atom_app для переезда на AW: ключ конфига, регистрация, КАЖДЫЙ вызов из легаси-цикла "
        "atomApptoCAN_node.cpp со строкой и функцией, входные CAN-кадры (есть ли на шине BSW AW-адаптера), мосты, "
        "файлы, потоки, тесты, гейт критерия ADAS-52330. node — rc, RCNode, rc_node. Перед планом переезда — это, "
        "а не поиск по файлу.",
        _aw_passport,
    ),
    "create_mr": (
        {"project": _STR, "source": _STR, "target": _STR, "title": _STR, "description": _STR},
        ["project", "source", "target"],
        "Создать MR из запушенной ветки.",
        _create_mr,
    ),
}


def _tool_list(tools=None):
    tools = TOOLS if tools is None else tools
    return [
        {
            "name": n,
            "description": d,
            "inputSchema": {"type": "object", "properties": props, "required": req},
        }
        for n, (props, req, d, _h) in tools.items()
    ]


# Только чтение — повтор того же вызова в течение CACHE_TTL_S отдаётся из памяти с пометкой (22.11 ревью сессий:
# mr_discussions/jira_issue звались дважды подряд). 26.11: с постоянным `opencode serve` процесс MCP живёт часами
# на все ходы — кэш без срока отдавал через час старый тикет и рос без предела; теперь срок и предел записей.
CACHEABLE = {
    "mr_info", "mr_diff", "mr_discussions", "jira_issue", "jira_search", "gitlab_file", "gitlab_tree", "gitlab_grep",
    "gitlab_projects", "aw_publishers", "bag_read", "bag_grep", "bag_stats", "bag_agg",
}


def _bad_args(name: str, spec, args: dict) -> str:
    """Неизвестное имя аргумента или нет обязательного → ошибка со списком полей; иначе пусто.

    26.11 (проверка ревью сессий 25.11): jira_issue({ticket}) вместо {key}, build_contents({commit}) вместо {ref} —
    обработчик падал KeyError или молча игнорировал поле, модель искала сигнатуру search()-ем по 2–3 шага."""
    props, required = spec[0], spec[1]
    unknown = [k for k in args if k not in props]
    missing = [k for k in required if args.get(k) in (None, "")]
    if not (unknown or missing):
        return ""
    fields = ", ".join(f"{k}{'*' if k in required else ''}" for k in props)
    why = "; ".join(
        ([f"нет такого параметра: {', '.join(unknown)}"] if unknown else [])
        + ([f"не задан обязательный: {', '.join(missing)}"] if missing else [])
    )
    return f"ERROR: {name}: {why}. Параметры: {fields} (* — обязательный)"


CACHE_TTL_S = 600
CACHE_MAX = 64


def _call(tools: dict, cache: dict, lock, mid, name: str, args: dict, keylocks: dict) -> None:
    import contextlib
    import threading

    key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False)) if name in CACHEABLE else None
    if key:
        with lock:
            kl = keylocks.setdefault(key, threading.Lock())
    with kl if key else contextlib.nullcontext():  # тот же вызов одновременно — второй ждёт и берёт из кэша
        _call_one(tools, cache, lock, mid, name, args, key)


def _call_one(tools: dict, cache: dict, lock, mid, name: str, args: dict, key) -> None:
    import time

    bad = _bad_args(name, tools[name], args) if name in tools else f"ERROR: нет инструмента {name}"
    with lock:
        hit = cache.get(key) if key else None
        if hit and time.time() - hit[0] > CACHE_TTL_S:
            cache.pop(key, None)
            hit = None
    if bad:
        text = bad
    elif hit:
        text = "(повтор: этот вызов с теми же аргументами уже был недавно — ответ тот же)\n" + hit[1]
    else:
        try:
            text = tools[name][3](args)
            if key and not str(text).startswith("ERROR"):
                with lock:
                    cache[key] = (time.time(), str(text))
                    while len(cache) > CACHE_MAX:
                        cache.pop(next(iter(cache)))
        except Exception as e:  # noqa: BLE001 — ошибка тулзы = текст агенту, не краш
            text = f"ERROR: {type(e).__name__}: {e}"
    _send({"jsonrpc": "2.0", "id": mid,
           "result": {"content": [{"type": "text", "text": str(text)[:400_000]}], "isError": False}})


def serve(tools: dict, server_name: str):
    """stdio JSON-RPC цикл MCP над словарём {имя: (props, required, описание, обработчик)}. Вызовы инструментов —
    в пуле потоков, ответы по id: 26.11 (ревью) один процесс MCP на все ходы постоянного `opencode serve`, и долгий
    build_check (минуты) блокировал MCP-вызовы второго слота модели и чата."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    cache: dict = {}
    keylocks: dict = {}
    lock = threading.Lock()
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        mid, method, params = req.get("id"), req.get("method"), req.get("params") or {}
        if method == "initialize":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": server_name, "version": "0.1"},
                    },
                }
            )
        elif method == "notifications/initialized":
            pass
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": mid, "result": {"tools": _tool_list(tools)}})
        elif method == "tools/call":
            pool.submit(_call, tools, cache, lock, mid, params.get("name"), params.get("arguments") or {}, keylocks)
        elif mid is not None:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {"code": -32601, "message": "method not found"},
                }
            )
    pool.shutdown(wait=True)  # stdin закрыт — дождаться начатых вызовов


def main():
    serve(TOOLS, "orc-gitlab")


if __name__ == "__main__":
    main()
