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
BRANCH = re.compile(r"(?<![\w/.-])((?:test|temp)/[\w.\-/]*[\w])")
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
