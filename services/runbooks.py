"""Рунбуки — курированный ориентир на проект.

Один рукописный md на проект: карта «где что», «симптом→файл», подводные камни.
Читается ПЕРВЫМ в анализе, но уступает коду при расхождении. Re-read на каждый
вызов.
"""

from __future__ import annotations

import os


def join_runbooks(*parts: str) -> str:
    """Склейка рунбуков (юзкейс + репо) в один блок; пустые отбрасываются."""
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


class Runbooks:
    def __init__(self, mapping: dict[str, str], base_dir: str):
        self.mapping = mapping or {}  # project -> путь к md
        self.base = base_dir

    def path(self, project: str) -> str:
        """Абсолютный путь к рунбуку проекта или '' — модель перечитывает по нему (cwd у неё другой)."""
        rel = self.mapping.get(project) or ""
        return (rel if os.path.isabs(rel) else os.path.join(self.base, rel)) if rel else ""

    def skill(self, project: str) -> str:
        """Имя скилла, если рунбук — скилл (config/skills/<имя>/SKILL.md), иначе ''."""
        p = self.path(project)
        return os.path.basename(os.path.dirname(p)) if p.endswith("/SKILL.md") else ""

    def item(self, project: str) -> tuple[str, str, str, str]:
        """(имя, текст, путь, скилл) — для prompts.runbooks_once."""
        return project, self.get(project), self.path(project), self.skill(project)

    def get(self, project: str) -> str:
        """Текст рунбука проекта или '' (чистая деградация без рунбука)."""
        rel = self.mapping.get(project)
        if not rel:
            return ""
        path = rel if os.path.isabs(rel) else os.path.join(self.base, rel)
        if not os.path.exists(path):
            return ""
        with open(path, encoding="utf-8") as f:  # перечитываем каждый раз
            return f.read()
