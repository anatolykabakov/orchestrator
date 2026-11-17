"""Пин пакета в накатную ветку adcu (test/* | temp/*) по просьбе в чате: «закинь <пакет/версия@atom/канал> в ветку».

Меняется только conan/conanfile.py: строка требования пакета → новый ref. Пины, которых пакет требует сам
(local_map_builder@mr-182 тянет adas-spec@mr-159), conan 2 молча перебивает пином ветки — они видны в секции
`Overrides` лок-файла: «не-stable ref → перебит». Такие тоже ставим, если пакет уже пинован в conanfile.
Перед push — граф conan (generate_conan_lockfile во временный файл, лок ветки не трогаем); push без force.
17.11: «@qwen закинь local_map_builder/…@atom/mr-182 в ветку из поста» ушло правкой в !182 — не та цель.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile

PROJECT = "adas/mw/adcu/adcu_soc_sw"
CONANFILE = "conan/conanfile.py"
BRANCH = re.compile(r"(?:(?<=/-/tree/)|(?<![\w/.-]))((?:test|temp)/[\w.\-/]*[\w])")  # и ссылка …/-/tree/<ветка>
REF = re.compile(r"(?<![\w.-])([a-z0-9][a-z0-9_\-]*)/([\w.+\-]+)@([\w\-]+)/([\w.\-]+)")
_OVERRIDE = re.compile(r"^\s+(\S+@\S+?)(?:#\w+)?:\s*\[")


def branch_of(*texts: str) -> str:
    """Накатная ветка из текста действия / сообщения / корня треда (первая найденная)."""
    for t in texts:
        m = BRANCH.search(t or "")
        if m:
            return m.group(1)
    return ""


def refs_of(text: str) -> list[str]:
    """Полные conan-ref'ы `имя/версия@user/канал` из текста, без повторов."""
    out = []
    for m in REF.finditer(text or ""):
        ref = m.group(0)
        if ref not in out:
            out.append(ref)
    return out


def _name(ref: str) -> str:
    return ref.split("/", 1)[0]


def pinned(conanfile: str) -> dict[str, str]:
    """Пины conanfile: имя → ref (как в кавычках)."""
    return {_name(m.group(1)): m.group(1) for m in re.finditer(r"[\"']((?:%s))[\"']" % REF.pattern, conanfile)}


def apply(conanfile: str, refs: list[str]) -> tuple[str, list[str], list[str]]:
    """Подставить refs в строки требований → (текст, заменённые «старый → новый», чего в conanfile нет).
    Нового требования не добавляем: пакета нет в conanfile — значит, его тянет кто-то другой, это не пин ветки."""
    have = pinned(conanfile)
    done, missing = [], []
    for ref in refs:
        old = have.get(_name(ref))
        if not old:
            missing.append(ref)
            continue
        if old != ref:
            conanfile = re.sub(r"([\"'])%s\1" % re.escape(old), lambda m: m.group(1) + ref + m.group(1), conanfile)
            done.append(f"{old} → {ref}")
    return conanfile, done, missing


def overridden(log: str) -> list[str]:
    """Секция Overrides вывода conan: ref'ы не со stable-канала, которые граф перебил (их хотел пакет)."""
    out, inside = [], False
    for line in (log or "").splitlines():
        if not line.startswith((" ", "\t")):
            inside = line.strip() == "Overrides"
            continue
        m = _OVERRIDE.match(line) if inside else None
        if m and not m.group(1).endswith("/stable") and m.group(1) not in out:
            out.append(m.group(1))
    return out


def dependent(log: str, conanfile: str, base_log: str = "") -> tuple[list[str], list[str]]:
    """Пины, которых требуют новые пакеты → (добавить, неоднозначно). Только перебитые заново (в графе ветки до
    правки их не было — старые перебивки чужих пакетов не наше дело), только для пакетов, пинованных в conanfile
    и не совпадающих с текущим пином; два разных ref'а одного пакета — решает человек."""
    have = pinned(conanfile)
    old = set(overridden(base_log))
    want: dict[str, list[str]] = {}
    for ref in [r for r in overridden(log) if r not in old]:
        if REF.fullmatch(ref) and _name(ref) in have and have[_name(ref)] != ref:
            want.setdefault(_name(ref), []).append(ref)
    return [v[0] for v in want.values() if len(v) == 1], [r for v in want.values() if len(v) > 1 for r in v]


def check_graph(path: str, timeout: int = 900) -> tuple[bool, str]:
    """Граф conan ветки: generate_conan_lockfile во временный файл (conan.lock ветки не меняем) → (ok, лог)."""
    with tempfile.TemporaryDirectory(prefix="ride_pin.") as tmp:
        out = os.path.join(tmp, "check.lock")
        cmd = f"source script/conan.sh >/dev/null 2>&1; generate_conan_lockfile conan conan/conan.lock {out} 2>&1"
        r = subprocess.run(
            ["bash", "-c", cmd],
            cwd=path,
            env={**os.environ, "PROJECT_ROOT": path},
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    return r.returncode == 0, r.stdout or ""


def _tail(log: str, n: int = 3) -> str:
    lines = [x for x in (log or "").splitlines() if x.strip()]
    return " | ".join(lines[-n:])[:300]


def pin(ctx, branch: str, refs: list[str], ref: str) -> dict:
    """Пины в ветку: граф до правки → правка conanfile → граф (+ зависимые пины, один раунд) → коммит → push.
    → {"ok": True, "sha", "done": [...]} или {"refused": причина}."""
    from ...services.repo import repo_lock
    from .. import work
    from ..taskctx import lockdir

    git = ctx.services.git
    if not git:
        return {"refused": "нет git-сервиса"}
    with repo_lock(lockdir(ctx), PROJECT):
        wt = git.worktree_at_branch(PROJECT, branch, branch, name="pin-" + branch)
        if not wt:
            return {"refused": f"ветки {branch} в adcu нет (или fetch упал)"}
        with git.temporary(wt):
            path = os.path.join(wt.path, CONANFILE)
            with open(path, encoding="utf-8") as f:
                text = f.read()
            text, done, missing = apply(text, refs)
            if missing:
                return {"refused": "в conanfile нет требования: " + ", ".join(missing)}
            if not done:
                return {"refused": "эти пины в ветке уже стоят"}
            base_ok, base_log = check_graph(wt.path)
            if not base_ok:
                return {"refused": "граф conan ветки не собирается и до правки: " + _tail(base_log)}
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            ok, log = check_graph(wt.path)
            extra, ambiguous = dependent(log, text, base_log) if ok else ([], [])
            if ambiguous:
                return {"refused": "пакет требует разные версии: " + ", ".join(ambiguous)}
            if extra:
                text, more, _ = apply(text, extra)
                done += more
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                ok, log = check_graph(wt.path)
                left, _ = dependent(log, text, base_log) if ok else ([], [])
                if left:
                    return {"refused": "после зависимых пинов граф всё ещё перебивает: " + ", ".join(left)}
            if not ok:
                return {"refused": "граф conan не собрался: " + _tail(log)}
            files = work.commit(ctx, wt, f"Pin {', '.join(refs)} for {branch}")
            if files != [CONANFILE]:
                return {"refused": "правка вышла за conanfile: " + ", ".join(files)}
            mr = {"id": f"{PROJECT}@{branch}", "project": PROJECT, "branch": branch}
            pushed = work.push(ctx, mr, wt, "push ride pin", ref=ref)
            if pushed is None:
                return {"dry": True, "done": done}
            if not pushed:
                return {"refused": f"push в {branch} отклонён (ветку двигали — повтори)"}
            return {"ok": True, "sha": git.rev_parse(wt.path, "HEAD")[:9], "done": done}


_RIDE = re.compile(r"^test/(\d+)\.(\d+)\.(\d+)$")


def _ver(branch: str) -> tuple[int, ...] | None:
    m = _RIDE.match(branch)
    return tuple(int(x) for x in m.groups()) if m else None


def previous(branches: list[str], branch: str) -> str:
    """Прошлая накатка: наибольшая test/Г.Н.N меньше текущей (ветки с суффиксом — не накатки)."""
    cur = _ver(branch)
    older = [b for b in branches if cur and _ver(b) and _ver(b) < cur]
    return max(older, key=_ver) if older else ""


def pin_diff(old: str, new: str) -> list[str]:
    """Разница пинов двух conanfile → «пакет: было → стало» (+ появились / убраны)."""
    a, b = pinned(old), pinned(new)
    out = []
    for name in sorted(set(a) | set(b)):
        if a.get(name) != b.get(name):
            was = a[name].split("/", 1)[1] if name in a else "нет"
            now = b[name].split("/", 1)[1] if name in b else "убран"
            out.append(f"{name}: {was} → {now}")
    return out


def _lines(items: list[str], cap: int) -> str:
    more = f"\n- … ещё {len(items) - cap}" if len(items) > cap else ""
    return "\n".join(f"- {x}" for x in items[:cap]) + more if items else "- нет"


def render_facts(
    branch: str,
    ahead: list[str],
    behind: list[str],
    vs_master: list[str],
    prev: str,
    vs_prev: list[str],
    mrs: list[str],
) -> str:
    """Блок фактов о накатной ветке для промпта чата (сравнение посчитано кодом — модели только пересказать)."""
    return (
        f"# НАКАТНАЯ ВЕТКА {branch} (adcu_soc_sw) — факты из git/GitLab на сейчас. «Что в ветке» отвечай по ним: что едет, что из master не едет, чем отличается от прошлой накатки, какие MR ещё не влиты (и конфликтуют ли)\n"
        f"Коммиты ветки, которых нет в master ({len(ahead)}):\n{_lines(ahead, 15)}\n"
        f"Коммиты master, которых нет в ветке ({len(behind)}) — в накатку НЕ попадут:\n{_lines(behind, 15)}\n"
        f"Пины conanfile: текущий master → ветка:\n{_lines(vs_master, 30)}\n"
        + (f"Пины conanfile: прошлая накатка {prev} → ветка:\n{_lines(vs_prev, 30)}\n" if prev else "")
        + f"Открытые MR в ветку (ещё НЕ влиты — их изменений в ветке нет):\n{_lines(mrs, 15)}"
    )


def facts(ctx, branch: str) -> str:
    """Факты о накатной ветке: fetch в клоне демона (под repo_lock), log/show по refs, открытые MR из GitLab.
    Не получилось (нет ветки, сеть) — пусто: чат ответит без блока."""
    from ...services.repo import daemon_path, git_authurl, git_net, repo_lock
    from ..taskctx import lockdir

    base = daemon_path(ctx.settings, PROJECT)
    if not os.path.isdir(base):
        return ""
    gl = ctx.services.gitlab
    remote = git_authurl(gl, PROJECT) or "origin"

    def git(*a) -> str:
        return subprocess.run(["git", "-C", base, *a], capture_output=True, text=True).stdout

    ls = git_net(["git", "-C", base, "ls-remote", remote, "refs/heads/test/*"], log=ctx.log, what="ls-remote")
    rides = [x.split("refs/heads/", 1)[1] for x in (ls.stdout or "").split() if x.startswith("refs/heads/")]
    if ls.returncode != 0 or branch not in rides:
        return ""
    prev = previous(rides, branch)
    opened = []
    try:
        enc = PROJECT.replace("/", "%2F")
        opened = (
            gl.cli.json("GET", f"/api/v4/projects/{enc}/merge_requests?state=opened&target_branch={branch}&per_page=20")
            or []
        )
    except Exception as e:  # noqa: BLE001 — без MR факты всё равно полезны
        ctx.log.info(f"ride facts: MR в {branch} не прочитаны ({type(e).__name__})")
    specs = [f"+refs/heads/{b}:refs/orc-ride/{k}" for k, b in {"master": "master", "ride": branch}.items()]
    specs += [f"+refs/heads/{prev}:refs/orc-ride/prev"] if prev else []
    specs += [f"+refs/merge-requests/{m['iid']}/head:refs/orc-ride/mr-{m['iid']}" for m in opened]
    with repo_lock(lockdir(ctx), PROJECT):
        r = git_net(["git", "-C", base, "fetch", "-q", remote, *specs], log=ctx.log, what=f"fetch {branch}")
    if r.returncode != 0:
        return ""

    def log(rng: str) -> list[str]:
        return [x for x in git("log", "--format=%h %an: %s", rng).splitlines() if x]

    def conanfile(k: str) -> str:
        return git("show", f"refs/orc-ride/{k}:{CONANFILE}")

    def conflicts(mr: str) -> bool:
        """has_conflicts в списке MR GitLab пересчитывает лениво (17.11 !2914: False при конфликте в conan.lock
        после пина LMB) — считаем сами: трёхсторонний merge-tree (git 2.34 — старая форма) с маркерами."""
        mb = git("merge-base", "refs/orc-ride/ride", mr).strip()
        if not mb:
            return False
        r = subprocess.run(
            ["git", "-C", base, "merge-tree", mb, "refs/orc-ride/ride", mr], capture_output=True, text=True
        )
        return "<<<<<<<" in r.stdout or "Cannot merge binary" in r.stderr  # conan.lock в .gitattributes — binary

    mrs = []
    for m in opened:
        state = "конфликт с веткой" if conflicts(f"refs/orc-ride/mr-{m['iid']}") else "сливается без конфликтов"
        who = (m.get("author") or {}).get("username", "?")
        mrs.append(f"!{m['iid']} {who}: {m.get('title', '')[:80]} — {state}")
    return render_facts(
        branch,
        log("refs/orc-ride/master..refs/orc-ride/ride"),
        log("refs/orc-ride/ride..refs/orc-ride/master"),
        pin_diff(conanfile("master"), conanfile("ride")),
        prev,
        pin_diff(conanfile("prev"), conanfile("ride")) if prev else [],
        mrs,
    )
