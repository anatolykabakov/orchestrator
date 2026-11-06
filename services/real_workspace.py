"""RealWorkspace — read-only инструменты над реальным чекаутом (прод-замена FakeWorkspace).

Duck-typed под FakeWorkspace (read_file/grep), подпёрт git grep + файловой системой,
путь в песочнице чекаута проекта. Проект → путь чекаута из settings.checkouts.
"""
from __future__ import annotations

import os
import subprocess

from .tools import PathEscape


class RealWorkspace:
    def __init__(self, checkouts: dict[str, str]):
        self.checkouts = {k: os.path.realpath(os.path.expanduser(v))
                          for k, v in (checkouts or {}).items()}

    def _root(self, project: str) -> str | None:
        return self.checkouts.get(project)

    def _safe(self, root: str, path: str) -> str:
        full = os.path.realpath(os.path.join(root, path))
        if full != root and not full.startswith(root + os.sep):
            raise PathEscape(f"путь вне чекаута: {path!r}")
        return full

    def read_file(self, project: str, path: str, start: int = 1, end: int = 0) -> str:
        root = self._root(project)
        if not root:
            return f"ERROR: нет чекаута для {project}"
        full = self._safe(root, path)
        if not os.path.isfile(full):
            return f"ERROR: нет файла {path}"
        with open(full, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        end = end or len(lines)
        shown = lines[max(0, start - 1):end]
        return "\n".join(f"{start + i}: {ln}" for i, ln in enumerate(shown))[:4000]

    def grep(self, project: str, pattern: str) -> list[tuple[str, int, str]]:
        root = self._root(project)
        if not root:
            return []
        r = subprocess.run(["git", "grep", "-nIE", "--no-color", pattern],
                           cwd=root, capture_output=True, text=True)
        out = []
        for ln in r.stdout.splitlines()[:80]:
            # формат path:lineno:text
            parts = ln.split(":", 2)
            if len(parts) == 3 and parts[1].isdigit():
                out.append((parts[0], int(parts[1]), parts[2].strip()))
        return out
