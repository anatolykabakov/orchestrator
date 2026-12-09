"""Откат указателя подмодуля чужим коммитом CI — вернуть кодом (fix-pipeline, шаг «subdrift»).

21.11 adcu_soc_sw!2949: коммит CI Robot «style: apply lint rules» вместе со стилем откатил подмодуль app/atom/fusa
на более старый указатель (lint-джоба берёт подмодуль из своего несвежего чекаута) — в MR приехала старая FuSa,
её тесты упали, а кодер исправить не мог (инструмент правки не пишет указатели подмодулей). Если указатель
подмодуля в MR менял ТОЛЬКО бот CI и сдвинул НАЗАД (новый коммит — предок прежнего), указатель возвращается к развилке
с target коммитом поверх ветки, без чекаута (git plumbing), и пушится. Указатель, который менял человек или задача,
или бот сдвинул вперёд (30.11 adcu!3006), не трогается. follow_plan — указатель за MR подмодуля (шаг subfollow).
"""

from __future__ import annotations

import os
import re
import tempfile
from orchestrator.core.services.vcs.repo import git as _git

BOTS = re.compile(r"(?i)ci robot|gitlab-ci|ci-bot|\bbot\b")


def gitlinks_changed(changes: list[dict]) -> list[str]:
    """Пути подмодулей, чей указатель меняет MR (API /changes: «-Subproject commit …»)."""
    return [c.get("new_path", "") for c in changes or [] if "Subproject commit" in (c.get("diff") or "")]


def need(ctx, gl, mr) -> list[str]:
    if not mr.get("mine"):
        return []
    try:
        return gitlinks_changed(gl.changes(mr["id"]))
    except Exception:  # noqa: BLE001
        return []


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


def _ptr(repo: str, ref: str, path: str) -> str:
    ptr = _git(repo, "ls-tree", ref, path).stdout.split()
    return ptr[2] if len(ptr) >= 3 and ptr[1] == "commit" else ""


def restore(
    repo: str, branch: str, target: str, paths: list[str], dry: bool = False, rollback=None
) -> tuple[list[str], str]:
    """→ (возвращённые пути, sha нового коммита или ''). Только пути, которые меняли одни боты CI.
    rollback(path, new, old) → True, если указатель бота — откат назад (new — предок old). 30.11 adcu!3006: коммит
    бота после rebase ветки нёс указатель ВПЕРЁД — на ветку atom_addon!336, а restore вернул развилку с master
    (atom_addon без правила дедупа). С проверкой возвращаем только откат; без неё — как раньше."""
    _git(repo, "fetch", "-q", "origin", branch, target)
    head, tgt = f"origin/{branch}", f"origin/{target}"
    base = _git(repo, "merge-base", tgt, head).stdout.strip()
    if not base:
        return [], ""
    fix = []
    for p in paths:
        authors = {a for a in _git(repo, "log", "--format=%an", f"{base}..{head}", "--", p).stdout.splitlines() if a}
        if authors and all(BOTS.search(a) for a in authors):
            old, new = _ptr(repo, base, p), _ptr(repo, head, p)
            if old and (rollback is None or rollback(p, new, old)):
                fix.append((p, old))
    if not fix or dry:
        return [p for p, _ in fix], ""
    msg = "fix: вернуть указатели подмодулей, откатанные коммитом CI\n\n" + "\n".join(
        f"- {p} → {sha[:9]} (как на развилке с {target}; бот CI откатил назад)" for p, sha in fix
    )
    sha = commit_pointers(repo, branch, fix, msg)
    return [p for p, _ in fix], sha


def commit_pointers(repo: str, branch: str, updates: list[tuple[str, str]], msg: str) -> str:
    """Указатели подмодулей [(путь, sha)] коммитом поверх origin/<branch> без чекаута (plumbing) и push → sha."""
    head = f"origin/{branch}"
    with tempfile.TemporaryDirectory() as d:
        env = {**os.environ, "GIT_INDEX_FILE": os.path.join(d, "index")}
        _git(repo, "read-tree", head, env=env)
        for p, sha in updates:
            _git(repo, "update-index", "--cacheinfo", f"160000,{sha},{p}", env=env)
        tree = _git(repo, "write-tree", env=env).stdout.strip()
    sha = _git(repo, "commit-tree", tree, "-p", _git(repo, "rev-parse", head).stdout.strip(), "-m", msg).stdout.strip()
    if not sha:
        raise RuntimeError("commit-tree не дал коммита — указатели не записал")
    r = _git(repo, "push", "-q", "origin", f"{sha}:refs/heads/{branch}")
    if r.returncode != 0:  # 22.11: раньше — молча «менял не только бот»
        raise RuntimeError(f"push указателей подмодулей не прошёл: {(r.stderr or '').strip()[:200]}")
    return sha


def sub_project(repo: str, ref: str, path: str, super_project: str = "") -> str:
    """Проект GitLab подмодуля path по .gitmodules в ref: git@host:g/x.git, https://host/g/x.git, ../x.git."""
    text = _git(repo, "show", f"{ref}:.gitmodules").stdout
    url, cur = "", {}
    for line in text.splitlines() + ["[end]"]:
        line = line.strip()
        if line.startswith("["):
            if cur.get("path") == path:
                url = cur.get("url", "")
                break
            cur = {}
        elif "=" in line:
            k, _, v = line.partition("=")
            cur[k.strip()] = v.strip()
    if not url:
        return ""
    if url.startswith(("../", "./")) and super_project:
        parts = super_project.split("/")[:-1]
        for seg in url.split("/"):
            if seg == "..":
                parts = parts[:-1]
            elif seg not in (".", ""):
                parts.append(seg)
        return "/".join(parts).removesuffix(".git")
    m = re.search(r"(?:@[^:/]+:|://[^/]+/)(.+?)(?:\.git)?/?$", url)
    return m.group(1) if m else ""


def follow_plan(repo: str, branch: str, target: str, paths: list[str], gl, super_project: str, key: str) -> list[dict]:
    """Куда вести указатели подмодулей MR за MR подмодуля → [{path, old, new, why}] (new '' — только сообщить).
    30.11 adcu!3006: atom_addon!336 влит со squash (rebase_merge) — коммит ветки не в master, после удаления ветки
    указатель осиротел бы; вершина открытого MR той же задачи ушла вперёд («upd resent interval») — указатель отстал."""
    head = f"origin/{branch}"
    out = []
    for p in paths:
        ptr = _ptr(repo, head, p)
        sub = sub_project(repo, head, p, super_project)
        if not ptr or not sub:
            continue
        try:
            target_sub = gl.default_branch(sub)
            if gl.is_ancestor(sub, ptr, target_sub):
                continue  # уже на коммите из target подмодуля
            mrs = gl.cli.json("GET", f"/api/v4/projects/{gl._enc(sub)}/repository/commits/{ptr}/merge_requests") or []
        except Exception:  # noqa: BLE001 — GitLab не ответил: следующий прогон
            continue
        merged = [m for m in mrs if m.get("state") == "merged"]
        if merged:
            m = merged[0]
            new = m.get("merge_commit_sha") or m.get("squash_commit_sha") or ""
            if new and new != ptr:
                out.append({"path": p, "old": ptr, "new": new, "why": f"{sub.rsplit('/', 1)[-1]}!{m['iid']} влит"})
            continue
        same = [
            m
            for m in mrs
            if m.get("state") == "opened"
            and key
            and re.search(rf"(?<![\w-]){re.escape(key)}(?!\d)", f"{m.get('title', '')} {m.get('source_branch', '')}")
        ]
        if same:
            m = same[0]
            new = m.get("sha") or ""
            try:
                ahead = bool(new) and new != ptr and gl.is_ancestor(sub, ptr, new)
            except Exception:  # noqa: BLE001
                ahead = False
            if ahead:
                out.append(
                    {
                        "path": p,
                        "old": ptr,
                        "new": new,
                        "why": f"вершина {sub.rsplit('/', 1)[-1]}!{m['iid']} (та же задача) ушла вперёд",
                    }
                )
            continue
        if any(m.get("state") == "opened" for m in mrs):
            continue  # MR подмодуля другой задачи — не наш, не ведём
        closed = [m for m in mrs if m.get("state") == "closed"]
        why = (
            f"{sub.rsplit('/', 1)[-1]}!{closed[0]['iid']} закрыт без мержа"
            if closed
            else "коммита нет ни в target, ни в MR подмодуля (осиротел после rebase?)"
        )
        out.append({"path": p, "old": ptr, "new": "", "why": why})
    return out
