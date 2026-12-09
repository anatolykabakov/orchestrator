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
from orchestrator.core.services.vcs.repo import git as _git
from orchestrator.core.services.vcs.repo import git as run_git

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


LOCK = "conan/conan.lock"


def check_graph(path: str, out: str = "", timeout: int = 900) -> tuple[bool, str]:
    """Граф conan ветки: generate_conan_lockfile (база — conan.lock ветки) → (ok, лог). out пусто — во временный
    файл (лок ветки не меняем), иначе — записать лок туда."""
    with tempfile.TemporaryDirectory(prefix="ride_pin.") as tmp:
        dest = out or os.path.join(tmp, "check.lock")
        cmd = f"source script/conan.sh >/dev/null 2>&1; generate_conan_lockfile conan {LOCK} {dest} 2>&1"
        r = subprocess.run(
            ["bash", "-c", cmd],
            cwd=path,
            env={**os.environ, "PROJECT_ROOT": path, "CONAN_OUTPUT_DIR": tmp},
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    return r.returncode == 0, r.stdout or ""


def _tail(log: str, n: int = 3) -> str:
    lines = [x for x in (log or "").splitlines() if x.strip()]
    return " | ".join(lines[-n:])[:300]


def apply_pins(path: str, refs: list[str]) -> dict:
    """Пины в conanfile чекаута path: граф до правки → правка → граф (+ зависимые пины, один раунд).
    → {"done": [...]} | {"refused": причина}. Без коммита: его делает вызывающий (pin — в ветку, подготовка наката)."""
    cf = os.path.join(path, CONANFILE)
    with open(cf, encoding="utf-8") as f:
        text = f.read()
    text, done, missing = apply(text, refs)
    if missing:
        return {"refused": "в conanfile нет требования: " + ", ".join(missing)}
    if not done:
        return {"refused": "эти пины в ветке уже стоят"}
    base_ok, base_log = check_graph(path)
    if not base_ok:
        return {"refused": "граф conan ветки не собирается и до правки: " + _tail(base_log)}
    with open(cf, "w", encoding="utf-8") as f:
        f.write(text)
    ok, log = check_graph(path)
    extra, ambiguous = dependent(log, text, base_log) if ok else ([], [])
    if ambiguous:
        return {"refused": "пакет требует разные версии: " + ", ".join(ambiguous)}
    if extra:
        text, more, _ = apply(text, extra)
        done += more
        with open(cf, "w", encoding="utf-8") as f:
            f.write(text)
        ok, log = check_graph(path)
        left, _ = dependent(log, text, base_log) if ok else ([], [])
        if left:
            return {"refused": "после зависимых пинов граф всё ещё перебивает: " + ", ".join(left)}
    if not ok:
        return {"refused": "граф conan не собрался: " + _tail(log)}
    return {"done": done}


def pin(ctx, branch: str, refs: list[str], ref: str) -> dict:
    """Пины в ветку: граф до правки → правка conanfile → граф (+ зависимые пины, один раунд) → коммит → push.
    → {"ok": True, "sha", "done": [...]} или {"refused": причина}."""
    from orchestrator.core.services.vcs.repo import repo_lock
    from orchestrator.agents.shared import land
    from orchestrator.agents.shared.session import lockdir

    git = ctx.services.git
    if not git:
        return {"refused": "нет git-сервиса"}
    with repo_lock(lockdir(ctx), PROJECT):
        wt = git.worktree_at_branch(PROJECT, branch, branch, name="pin-" + branch)
        if not wt:
            return {"refused": f"ветки {branch} в adcu нет (или fetch упал)"}
        with git.temporary(wt):
            r = apply_pins(wt.path, refs)
            if "refused" in r:
                return r
            done = r["done"]
            files = land.commit(ctx, wt, f"Pin {', '.join(refs)} for {branch}")
            if files != [CONANFILE]:
                return {"refused": "правка вышла за conanfile: " + ", ".join(files)}
            mr = {"id": f"{PROJECT}@{branch}", "project": PROJECT, "branch": branch}
            pushed = land.push(ctx, mr, wt, "push ride pin", ref=ref)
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
    """Прошлый накат: наибольшая test/Г.Н.N меньше текущей (ветки с суффиксом — не накаты)."""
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
        f"# НАКАТНАЯ ВЕТКА {branch} (adcu_soc_sw) — факты из git/GitLab на сейчас. «Что в ветке» отвечай по ним: что едет, что из master не едет, чем отличается от прошлого наката, какие MR ещё не влиты (и конфликтуют ли)\n"
        f"Коммиты ветки, которых нет в master ({len(ahead)}):\n{_lines(ahead, 15)}\n"
        f"Коммиты master, которых нет в ветке ({len(behind)}) — в накат НЕ попадут:\n{_lines(behind, 15)}\n"
        f"Пины conanfile: текущий master → ветка:\n{_lines(vs_master, 30)}\n"
        + (f"Пины conanfile: прошлый накат {prev} → ветка:\n{_lines(vs_prev, 30)}\n" if prev else "")
        + f"Открытые MR в ветку (ещё НЕ влиты — их изменений в ветке нет):\n{_lines(mrs, 15)}"
    )


def facts(ctx, branch: str) -> str:
    """Факты о накатной ветке: fetch в клоне демона (под repo_lock), log/show по refs, открытые MR из GitLab.
    Не получилось (нет ветки, сеть) — пусто: чат ответит без блока."""
    from orchestrator.core.services.vcs.repo import daemon_path, git_authurl, git_net, repo_lock
    from orchestrator.agents.shared.session import lockdir

    base = daemon_path(ctx.settings, PROJECT)
    if not os.path.isdir(base):
        return ""
    gl = ctx.services.gitlab
    remote = git_authurl(gl, PROJECT) or "origin"

    def git(*a) -> str:
        return run_git(base, *a).stdout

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
        r = run_git(base, "merge-tree", mb, "refs/orc-ride/ride", mr)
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


# --- умения: проверки без побочных эффектов, шаги демона, обновление ветки от master ---------------------------


def check_pin(ctx, c) -> str:
    """Проверка «pin» до действия: пакет назван полным ref'ом; названная ветка — накатная (ветку из треда ищет run)."""
    text = f"{c.arg} {c.text}"
    if not refs_of(c.arg) and not refs_of(text):
        return "нет пакета в виде `имя/версия@user/канал`"
    named = re.search(r"(?<![\w.-])[\w.-]+/[\w./-]*\d", c.arg)
    if not branch_of(text) and named and not refs_of(named.group(0) + "@x/y"):
        return "ветка не накатная: пиную только в test/… и temp/… adcu"
    return ""


def check_update(ctx, c) -> str:
    """Проверка «ride_update»: названа ветка — она накатная."""
    if re.search(r"\b(?:feature|fix|orc|master|main)/?", c.arg) and not branch_of(c.arg):
        return "обновляю от master только накатные ветки test/… и temp/… adcu"
    return ""


def own_pins(base_cf: str, branch_cf: str) -> list[str]:
    """Пины, которые ветка поменяла относительно точки ответвления (их при слиянии master оставляем)."""
    base = pinned(base_cf)
    return [ref for name, ref in pinned(branch_cf).items() if base.get(name) != ref]


def kept_over_master(own: list[str], master_cf: str) -> list[str]:
    """Пины master, которые перебивает ветка → «пакет: в master X, в ветке оставлен Y»."""
    m = pinned(master_cf)
    return [
        f"{_name(r)}: в master {m[_name(r)].split('/', 1)[1]}, в ветке оставлен {r.split('/', 1)[1]}"
        for r in own
        if _name(r) in m and m[_name(r)] != r
    ]


def update(ctx, branch: str, ref: str) -> dict:
    """Слить master в накатную ветку: merge --no-ff; конфликт только в conanfile / conan.lock — conanfile master +
    пины ветки, лок перегенерировать (он же проверка графа); конфликт в коде — отказ. Push без force (слияние
    поверх ветки). → {"ok", "sha", "commits", "kept"} | {"refused"} | {"dry"}."""
    from orchestrator.core.services.vcs.repo import repo_lock
    from orchestrator.agents.shared import land
    from orchestrator.agents.shared.session import lockdir

    git = ctx.services.git
    if not git:
        return {"refused": "нет git-сервиса"}
    with repo_lock(lockdir(ctx), PROJECT):
        wt = git.worktree_at_branch(PROJECT, branch, "master", name="ride-update-" + branch)
        if not wt:
            return {"refused": f"ветки {branch} в adcu нет (или fetch упал)"}
        with git.temporary(wt):
            behind = int(_git(wt.path, "rev-list", "--count", "HEAD..origin/master").stdout.strip() or 0)
            if not behind:
                return {"refused": "ветка уже содержит master"}
            mb = _git(wt.path, "merge-base", "HEAD", "origin/master").stdout.strip()
            path = os.path.join(wt.path, CONANFILE)
            with open(path, encoding="utf-8") as f:
                own = own_pins(_git(wt.path, "show", f"{mb}:{CONANFILE}").stdout, f.read())
            master_cf = _git(wt.path, "show", f"origin/master:{CONANFILE}").stdout
            _git(wt.path, "merge", "--no-ff", "--no-commit", "origin/master")
            conflicted = _git(wt.path, "diff", "--name-only", "--diff-filter=U").stdout.split()
            code = [f for f in conflicted if f not in (CONANFILE, LOCK)]
            if code:
                _git(wt.path, "merge", "--abort")
                return {"refused": "конфликт в коде, решают люди: " + ", ".join(code[:8])}
            for f in set(conflicted) & {CONANFILE, LOCK}:
                _git(wt.path, "checkout", "--theirs", f)  # версия master; пины ветки — ниже
            with open(path, encoding="utf-8") as f:
                text, _, missing = apply(f.read(), own)
            if missing:
                _git(wt.path, "merge", "--abort")
                return {"refused": "в master пакета больше нет, а ветка его пинует: " + ", ".join(missing)}
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            ok, log = check_graph(wt.path, out=os.path.join(wt.path, LOCK))
            if not ok:
                _git(wt.path, "merge", "--abort")
                return {"refused": "граф conan после слияния не собрался: " + _tail(log)}
            _git(wt.path, "add", CONANFILE, LOCK)
            r = _git(wt.path, "commit", "--no-verify", "-q", "-m", f"Merge master into {branch}")
            if r.returncode != 0:
                return {"refused": "коммит слияния не прошёл: " + (r.stderr or r.stdout)[:200]}
            mr = {"id": f"{PROJECT}@{branch}", "project": PROJECT, "branch": branch}
            pushed = land.push(ctx, mr, wt, "push ride update", ref=ref)
            kept = kept_over_master(own, master_cf)
            if pushed is None:
                return {"dry": True, "commits": behind, "kept": kept}
            if not pushed:
                return {"refused": f"push в {branch} отклонён (ветку двигали — повтори)"}
            return {"ok": True, "sha": git.rev_parse(wt.path, "HEAD")[:9], "commits": behind, "kept": kept}


def update_text(branch: str, r: dict) -> str:
    """Итог обновления ветки — человеку."""
    if r.get("refused"):
        return f"не обновил {branch} от master: {r['refused']}"
    kept = "".join(f"\n- {k}" for k in r.get("kept") or [])
    verb = "Влил бы (dry)" if r.get("dry") else "Влил"
    head = f"{verb} master в `{branch}` ({r.get('commits', 0)} коммитов из master), граф conan собрался"
    sha = f", коммит {r['sha']}" if r.get("sha") else ""
    return head + sha + (f". Пины ветки оставлены поверх master:{kept}" if kept else ".")


# --- коммит MR в накатную ветку бота: сборка и «чужое не тронуто» до push ----------------------------------------


def touched_nodes(before: str, after: str) -> set[str]:
    """Ноды atom_app, у которых между двумя версиями atomApptoCAN_node.cpp поменялись вызовы, регистрация, ключ
    конфига или которые появились/пропали."""
    from orchestrator.core.services.aw.migration import nodes

    b, a = nodes(before), nodes(after)

    def sig(n):
        return (n["registered"], n["key"], n["class"], sorted((c["method"], c["func"]) for c in n["calls"]))

    return {v for v in set(b) | set(a) if v not in a or v not in b or sig(a[v]) != sig(b[v])}


def foreign_changes(ride_before: dict, ride_after: dict, mr_base: dict, mr_head: dict) -> list[str]:
    """Что слияние меняет в накатной ветке сверх того, что меняет сам MR: ноды atom_app и пины conanfile.
    Каждая версия — {"main": текст atomApptoCAN_node.cpp, "conanfile": текст}. Пусто — чужое не тронуто."""
    own_nodes = touched_nodes(mr_base["main"], mr_head["main"])
    got_nodes = touched_nodes(ride_before["main"], ride_after["main"])
    own_pins = {d.split(":")[0] for d in pin_diff(mr_base["conanfile"], mr_head["conanfile"])}
    got_pins = {d.split(":")[0] for d in pin_diff(ride_before["conanfile"], ride_after["conanfile"])}
    out = [f"нода {v}: меняется, а MR её не трогает" for v in sorted(got_nodes - own_nodes)]
    out += [f"пин {p}: меняется, а MR его не трогает" for p in sorted(got_pins - own_pins)]
    return out


_MARKER = re.compile(r"^(<{7}|>{7}|={7})( |$)", re.M)


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def sub_paths(ctx) -> dict[str, str]:
    """Сабмодули adcu, правки которых катаем сдвигом ссылки (`fix_pipeline.submodules`): {проект: путь}."""
    allowed = set(ctx.settings.get("fix_pipeline.submodules", []) or [])
    if not allowed:
        return {}
    try:
        subs = ctx.services.gitlab.submodules(PROJECT, "master")
    except Exception:  # noqa: BLE001 — без .gitmodules — как раньше, сабмодули не катаем
        return {}
    return {s["project"]: s["path"] for s in subs or [] if s.get("project") in allowed}


class _Refused(Exception):
    """Отказ работы в накат: чекаут ветки наката откатывается (ride_work), причина — в {"refused"}."""


def _version(path: str, r: str) -> dict:
    """main и conanfile adcu в ревизии r."""
    from orchestrator.core.services.aw.migration import MAIN

    return {"main": _git(path, "show", f"{r}:{MAIN}").stdout, "conanfile": _git(path, "show", f"{r}:{CONANFILE}").stdout}


def ride_work(ctx, branch: str, land: dict, key: str, ref: str = "", resolve=None, supersede=None) -> dict:
    """Работа (тикет: MR adcu + MR пакетов) — одним коммитом прямо в накатную ветку бота, одна сборка.

    В чекауте ветки наката: squash MR adcu (его conan.lock не берём) → пины опубликованных сборок пакетов
    (+ зависимые) → конфликт в коде с правками дня — resolve(path, файлы) (ход сессии задачи; MR не трогается),
    правка — только в файлах MR и конфликтных, без маркеров; конфликт в conanfile (чужой пин) — отказ →
    lock ветки, перегенерированный по её графу → «чужое не тронуто» → сборка adcu + тесты → один коммит
    `ADAS-N: … (MR…)` в своей ветке `orc/ride-<версия>-<тикет>` — в ветку наката сами не пушим (18.11), MR в неё
    открывает ride_bot. → {"ok", "source", "sha", "nodes", "pins", "resolved", "mrs", "combined"} | {"refused"} | {"dry"}.
    """
    from orchestrator.core.services.vcs.repo import repo_lock
    from orchestrator.agents.shared.session import lockdir

    git = ctx.services.git
    if not git:
        return {"refused": "нет git-сервиса"}
    adcu = land.get("adcu")
    refs = [r for p in land.get("pkgs") or [] for r in p["refs"]]
    subs = land.get("subs") or []  # MR сабмодулей adcu (atom_addon): ссылка сабмодуля → голова MR
    mrs = ([adcu] if adcu else []) + [p["mr"] for p in land.get("pkgs") or []] + [s["mr"] for s in subs]
    names = [m["id"].rsplit("/", 1)[-1] for m in mrs]
    with repo_lock(lockdir(ctx), PROJECT):
        wt = git.prepared_checkout(PROJECT, branch)
        if not wt:
            return {"refused": f"ветки {branch} в adcu нет (или fetch упал)"}
        path = wt.path
        before, head0 = _version(path, "HEAD"), _git(path, "rev-parse", "HEAD").stdout.strip()
        sub_orig: dict[str, str] = {}  # сабмодуль → коммит до работы: reset --hard рабочее дерево сабмодуля не вернёт
        try:
            touched, conflicted, mr_base, mr_head = (
                _squash_mr(ctx, path, adcu, resolve) if adcu else ([], [], before, before)
            )
            pins_done = _ride_pins(path, refs, before, supersede) if refs else []
            if refs:
                touched.append(CONANFILE)
            touched += _ride_subs(git, wt, subs, sub_orig)
            _ride_commit(path, key, land, names, refs, touched, conflicted)
            after = _ride_check(ctx, path, before, mr_base, mr_head)
        except _Refused as e:
            _git(path, "merge", "--abort")
            _git(path, "reset", "-q", "--hard", head0)
            _restore_subs(path, sub_orig)
            return {"refused": str(e)}
        sha = git.rev_parse(path, "HEAD")
        out = {
            "sha": sha[:9],
            "nodes": sorted(touched_nodes(before["main"], after["main"])),
            "pins": pin_diff(before["conanfile"], after["conanfile"]) or pins_done,
            "resolved": conflicted,
            "mrs": names,
            "mr_ids": [m["id"] for m in mrs],
            "combined": supersede or {},
        }
        _git(path, "reset", "-q", "--hard", head0)  # в ветку наката сами не пушим (18.11): MR в неё
        _restore_subs(path, sub_orig)
        if ctx.dry_run:
            return {"dry": True, **out}
        return _push_source(ctx, path, branch, key, sha, out)


def _restore_subs(path: str, sub_orig: dict[str, str]) -> None:
    """Сабмодули — на коммиты до работы."""
    for sub, sha in sub_orig.items():
        if sha:
            _git(os.path.join(path, sub), "checkout", "-q", "-f", sha)


def _squash_mr(ctx, path: str, adcu: dict, resolve) -> tuple[list[str], list[str], dict, dict]:
    """squash MR adcu в чекаут ветки наката (lock — ветки наката); конфликт в коде — resolve, в conanfile — отказ.
    → (файлы MR, разрешённые конфликты, версия базы MR, версия головы MR)."""
    from orchestrator.core.services.vcs.repo import git_authurl, git_net

    iid = adcu["iid"]
    mref = f"refs/orc-ride/mr-{iid}"
    remote = git_authurl(ctx.services.gitlab, PROJECT) or "origin"
    f = git_net(
        ["git", "-C", path, "fetch", "-q", remote, f"+refs/merge-requests/{iid}/head:{mref}"],
        log=ctx.log,
        what=f"fetch !{iid}",
    )
    if f.returncode != 0:
        raise _Refused(f"ветку MR !{iid} не получил")
    if not int(_git(path, "rev-list", "--count", f"HEAD..{mref}").stdout.strip() or 0):
        raise _Refused("MR уже в накатной ветке")
    mb = _git(path, "merge-base", "HEAD", mref).stdout.strip()
    touched = _git(path, "diff", "--name-only", mb, mref).stdout.split()
    mr_base, mr_head = _version(path, mb), _version(path, mref)
    _git(path, "merge", "--squash", mref)
    conflicted = [f for f in _git(path, "diff", "--name-only", "--diff-filter=U").stdout.split() if f != LOCK]
    _git(path, "checkout", "HEAD", "--", LOCK)  # lock — ветки наката (перегенерируется ниже), не из MR
    if conflicted and (resolve is None or CONANFILE in conflicted):
        what = "конфликт пинов с веткой наката" if CONANFILE in conflicted else "конфликт со сборкой наката"
        raise _Refused(f"{what}: " + ", ".join(conflicted[:8]))
    if conflicted:
        resolve(path, conflicted)
        left = [f for f in conflicted if _MARKER.search(_read(os.path.join(path, f)))]
        if left:
            raise _Refused("модель не разрешила конфликт (маркеры остались): " + ", ".join(left[:8]))
    return touched, conflicted, mr_base, mr_head


def _ride_pins(path: str, refs: list[str], before: dict, supersede) -> list[str]:
    """Пины опубликованных сборок пакетов работы в conanfile ветки наката. → поставленные пины."""
    # пин, который сегодня уже поставил кто-то другой (в ветке наката ≠ master), не перетираем:
    # 18.11 Иван залил navigation@temp в 2026.47.3, а работа ADAS-52713 пинует navigation@mr-418
    master_cf = _git(path, "show", f"origin/master:{CONANFILE}").stdout
    day = {n: v for n, v in pinned(before["conanfile"]).items() if master_cf and pinned(master_cf).get(n) != v}
    # supersede: чужой пин заменяет совмещённая сборка (их коммит + мой MR, care/ride_combine) — пока он тот же
    sup = supersede or {}
    taken = [f"{n}: в ветке {day[n]}" for n in sorted({_name(r) for r in refs}) if n in day and sup.get(n) != day[n]]
    if taken:
        raise _Refused("пин уже поставлен другим в ветке наката — " + "; ".join(taken))
    r = apply_pins(path, refs)
    if "refused" in r and "уже стоят" not in r["refused"]:
        raise _Refused("пины: " + r["refused"])
    return r.get("done", [])


def _ride_subs(git, wt, subs: list[dict], sub_orig: dict[str, str]) -> list[str]:
    """Ссылки сабмодулей — на головы их MR (с чекаутом сабмодуля). → пути сабмодулей."""
    # 03.12 atom_addon!346 (пулы DA): правка аддона едет сдвигом ссылки сабмодуля на голову MR — сборка ниже
    # идёт уже с ней (чекаут сабмодуля, а не только gitlink)
    paths = []
    for s in subs:
        m, sub = s["mr"], s["path"]
        sub_orig.setdefault(sub, _git(os.path.join(wt.path, sub), "rev-parse", "HEAD").stdout.strip())
        head = m.get("sha") or "FETCH_HEAD"
        if not git.set_submodule(wt, sub, m["project"], f"refs/merge-requests/{m['iid']}/head", head):
            raise _Refused(f"сабмодуль {sub}: голову {m['id'].rsplit('/', 1)[-1]} не получил")
        paths.append(sub)
    return paths


def _ride_commit(path, key, land, names, refs, touched, conflicted) -> None:
    """Правка только в файлах MR/конфликтных → lock по графу ветки наката → один коммит `KEY: … (MR…)`."""
    from orchestrator.core.services.vcs.repo import lock_dep

    _git(path, "add", "-A")
    changed = _git(path, "diff", "--cached", "--name-only", "HEAD").stdout.split()
    extra = [f for f in changed if f not in touched and f not in conflicted and f != LOCK]
    if extra:
        raise _Refused("правка вышла за файлы MR: " + ", ".join(extra[:8]))
    if not [f for f in changed if f != LOCK]:
        raise _Refused("в ветке наката это уже есть — нечего докидывать")
    if any(lock_dep(path, f) for f in changed):
        ok, log = check_graph(path, out=os.path.join(path, LOCK))
        if not ok:
            raise _Refused("граф conan на ветке наката не собрался: " + _tail(log))
        _git(path, "add", LOCK)
    title = re.sub(rf"^\s*{re.escape(key)}\s*[:\-—]\s*", "", land.get("title", "")).strip() or key
    msg = f"{key}: {title} ({', '.join(names)})" + (f"\n\nПины: {', '.join(refs)}" if refs else "")
    c = _git(path, "commit", "--no-verify", "-q", "-m", msg)
    if c.returncode != 0:
        raise _Refused("коммит не прошёл: " + (c.stderr or c.stdout)[:200])


def _ride_check(ctx, path, before, mr_base, mr_head) -> dict:
    """Коммит не задевает чужого, сборка и тесты adcu зелёные. → версия после коммита."""
    from orchestrator.core.services.vcs.repo import build_ok

    after = _version(path, "HEAD")
    own = {"main": mr_head["main"], "conanfile": after["conanfile"]}  # пины коммита — наши (MR + пины работы)
    foreign = foreign_changes(before, after, {**mr_base, "conanfile": before["conanfile"]}, own)
    if foreign:
        raise _Refused("коммит задевает чужое: " + "; ".join(foreign[:6]))
    if not build_ok(ctx.settings, PROJECT, path, ctx.log, require=True):
        raise _Refused("сборка или тесты adcu на ветке наката красные — накат не трогаю")
    return after


def _push_source(ctx, path, branch, key, sha, out) -> dict:
    """Своя ветка под MR в накат: перезаписываем (+) — она только наша и только под этот MR."""
    from orchestrator.core.services.vcs.repo import git_authurl, git_net

    src = f"orc/ride-{branch.split('/', 1)[-1]}-{key}"
    remote = git_authurl(ctx.services.gitlab, PROJECT) or "origin"
    p = git_net(["git", "-C", path, "push", remote, f"+{sha}:refs/heads/{src}"], log=ctx.log, what=f"push {src}")
    if p.returncode != 0:
        return {"refused": f"push ветки {src} не прошёл: {(p.stderr or p.stdout)[-160:]}"}
    return {"ok": True, "source": src, **out}
