"""Что поменял автор (git в чекауте MR): строки для привязки комментариев, отпечаток диффа, дельта с прошлого ревью."""

from __future__ import annotations

import hashlib
import re

from orchestrator.core.services.vcs.repo import git as _git


def anchors(diff: str) -> dict[str, list[int]]:
    """Добавленные строки по файлам (номера новой версии) из unified diff."""
    out: dict[str, list[int]] = {}
    path, n = "", 0
    for line in (diff or "").splitlines():
        if line.startswith("+++ "):
            path = line[4:].removeprefix("b/").strip()
            continue
        m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if m:
            n = int(m.group(1))
            continue
        if not path or line.startswith("---"):
            continue
        if line.startswith("+"):
            out.setdefault(path, []).append(n)
            n += 1
        elif line.startswith("-"):
            continue
        else:
            n += 1
    return out


def mr_anchors(gl, mr, wt: str, target: str) -> dict[str, list[int]]:
    """Строки для привязки — из локального диффа чекаута: API /changes обрезает дифф больших файлов,
    и замечания по ним уходили общими комментариями (lmb!151: ekf_lane_estimator.cpp:0)."""
    local = _git(wt, "diff", "--unified=0", f"origin/{target}...HEAD").stdout
    return anchors(local) if local.strip() else anchors(gl.diff(mr["id"]))


def render_anchors(a: dict[str, list[int]]) -> str:
    def ranges(xs):
        out, start, prev = [], None, None
        for x in xs:
            if start is None:
                start = prev = x
            elif x == prev + 1:
                prev = x
            else:
                out.append(f"{start}-{prev}" if start != prev else str(start))
                start = prev = x
        if start is not None:
            out.append(f"{start}-{prev}" if start != prev else str(start))
        return ", ".join(out)

    return "\n".join(f"{p}: {ranges(xs)}" for p, xs in a.items()) or "(добавленных строк нет — line: null)"


_PIN = re.compile(r"""["'][\w.+-]+/[^"'@\s]+@[\w./-]+(?:#[0-9a-f]+)?["']""")


def fingerprint(wt: str, target: str) -> str:
    """Отпечаток изменений автора MR: дифф от merge-base с target без conan.lock, без строк с пинами пакетов
    и без номеров строк. Ребейз на свежий target и бамп пина его не меняют — повторное ревью моделью не нужно
    (неделя 16–20.11: mr-review — 21 ч модели, заметная часть — на такие сдвиги head)."""
    diff = _git(wt, "diff", "--unified=0", f"origin/{target}...HEAD", "--", ".", ":(exclude,glob)**/conan.lock").stdout
    keep = [
        ln
        for ln in diff.splitlines()
        if not ln.startswith(("@@", "index ", "diff --git", "--- ", "+++ ", "new file", "deleted file", "similarity"))
        and not (ln[:1] in "+-" and _PIN.search(ln))
    ]
    return hashlib.sha1("\n".join(keep).encode()).hexdigest()[:16]


def head(wt: str) -> str:
    return _git(wt, "rev-parse", "--short=12", "HEAD").stdout.strip()


def merge_base(wt: str, target: str) -> str:
    return _git(wt, "merge-base", f"origin/{target}", "HEAD").stdout.strip()[:12] or f"origin/{target}"


def stat(wt, base) -> str:
    """Оглавление изменений на старт хода: модель не ищет сама, какие файлы трогал MR."""
    st = _git(wt, "diff", "--stat=160", f"{base}...HEAD").stdout.strip()
    return f"\n\n## Файлы MR (git diff --stat)\n{st[:4000]}" if st else ""


def delta(wt, old: str, target: str) -> tuple[str, str]:
    """Что поменялось с прошлого ревью → (вид: none|commits|unknown, текст для промпта)."""
    head = _git(wt, "rev-parse", "HEAD").stdout.strip()
    if not old or old == head:
        return "none", "(новых изменений нет)"
    if _git(wt, "merge-base", "--is-ancestor", old, "HEAD").returncode == 0:
        stat = _git(wt, "diff", "--stat", f"{old}..HEAD").stdout[-4000:]
        diff = _git(wt, "diff", f"{old}..HEAD").stdout[:40000]
        return "commits", f"Коммиты после прошлого ревью ({old[:10]}..{head[:10]}):\n{stat}\n{diff}"
    return "unknown", (
        f"Ветку переписали (rebase): прошлый ревьюенный head {old[:10]} не предок текущего. "
        f"Сравни сам: `git range-diff origin/{target}...{old} origin/{target}...HEAD` "
        "(если коммит доступен) — и смотри только изменения автора, не target."
    )
