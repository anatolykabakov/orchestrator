"""Откат указателя подмодуля чужим коммитом CI — вернуть кодом (fix-pipeline, шаг «subdrift»).

21.11 adcu_soc_sw!2949: коммит CI Robot «style: apply lint rules» вместе со стилем откатил подмодуль app/atom/fusa
на более старый указатель (lint-джоба берёт подмодуль из своего несвежего чекаута) — в MR приехала старая FuSa,
её тесты упали, а кодер исправить не мог (инструмент правки не пишет указатели подмодулей). Если указатель
подмодуля в MR менял ТОЛЬКО бот CI, — указатель возвращается к развилке с target (как было до бота) коммитом
поверх ветки, без чекаута (git plumbing), и пушится. Указатель, который менял человек или задача, не трогается.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile

BOTS = re.compile(r"(?i)ci robot|gitlab-ci|ci-bot|\bbot\b")


def gitlinks_changed(changes: list[dict]) -> list[str]:
    """Пути подмодулей, чей указатель меняет MR (API /changes: «-Subproject commit …»)."""
    return [c.get("new_path", "") for c in changes or [] if "Subproject commit" in (c.get("diff") or "")]


def need(ctx, gl, mr) -> list[str]:
    if not mr.get("mine") or not hasattr(gl, "changes"):
        return []
    try:
        return gitlinks_changed(gl.changes(mr["id"]))
    except Exception:  # noqa: BLE001
        return []


def _git(repo, *a, env=None):
    return subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, env=env)


def bot_touched(repo: str, branch: str, target: str, paths: list[str]) -> list[str]:
    """Пути, указатель которых в ветке менял бот CI (хотя бы один из коммитов). 25.11 adcu!2970: указатель
    depend/atom_addon сдвинула сама задача (парный MR в addon) — «к тебе: сдвинут не только ботом» на каждый head
    был ложной тревогой: бот его не трогал, править нечего."""
    _git(repo, "fetch", "-q", "origin", branch, target)
    head, tgt = f"origin/{branch}", f"origin/{target}"
    base = _git(repo, "merge-base", tgt, head).stdout.strip()
    if not base:
        return []
    out = []
    for p in paths:
        authors = _git(repo, "log", "--format=%an", f"{base}..{head}", "--", p).stdout.splitlines()
        if any(BOTS.search(a) for a in authors if a):
            out.append(p)
    return out


def restore(repo: str, branch: str, target: str, paths: list[str], dry: bool = False) -> tuple[list[str], str]:
    """→ (возвращённые пути, sha нового коммита или ''). Только пути, которые меняли одни боты CI."""
    _git(repo, "fetch", "-q", "origin", branch, target)
    head, tgt = f"origin/{branch}", f"origin/{target}"
    base = _git(repo, "merge-base", tgt, head).stdout.strip()
    if not base:
        return [], ""
    fix = []
    for p in paths:
        authors = {a for a in _git(repo, "log", "--format=%an", f"{base}..{head}", "--", p).stdout.splitlines() if a}
        if authors and all(BOTS.search(a) for a in authors):
            ptr = _git(repo, "ls-tree", base, p).stdout.split()
            if len(ptr) >= 3 and ptr[1] == "commit":
                fix.append((p, ptr[2]))
    if not fix or dry:
        return [p for p, _ in fix], ""
    with tempfile.TemporaryDirectory() as d:
        env = {**os.environ, "GIT_INDEX_FILE": os.path.join(d, "index")}
        _git(repo, "read-tree", head, env=env)
        for p, sha in fix:
            _git(repo, "update-index", "--cacheinfo", f"160000,{sha},{p}", env=env)
        tree = _git(repo, "write-tree", env=env).stdout.strip()
    msg = "fix: вернуть указатели подмодулей, откатанные коммитом CI\n\n" + "\n".join(
        f"- {p} → {sha[:9]} (как на развилке с {target}; менял только бот CI)" for p, sha in fix
    )
    sha = _git(repo, "commit-tree", tree, "-p", _git(repo, "rev-parse", head).stdout.strip(), "-m", msg).stdout.strip()
    if not sha:
        raise RuntimeError("commit-tree не дал коммита — указатели не вернул")
    r = _git(repo, "push", "-q", "origin", f"{sha}:refs/heads/{branch}")
    if r.returncode != 0:  # 22.11: раньше — молча «менял не только бот»
        raise RuntimeError(f"push возврата указателей не прошёл: {(r.stderr or '').strip()[:200]}")
    return [p for p, _ in fix], sha
