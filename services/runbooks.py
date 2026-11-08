"""Рунбуки — курированный ориентир на проект (паттерн orchestra knowledge.md).

Один рукописный md на проект: карта «где что», «симптом→файл», подводные камни.
Читается ПЕРВЫМ в анализе, но уступает коду при расхождении. Re-read на каждый
вызов (как `knowledge: ... # re-read on every run` в orchestra settings.yaml).
"""

from __future__ import annotations

import os


def join_runbooks(*parts: str) -> str:
    """Склейка рунбуков (юзкейс + репо) в один блок; пустые отбрасываются."""
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def coder_preamble(*parts: str) -> str:
    """Рунбук-преамбула для промпта кодера (как в run_analysis): ориентир, верь коду."""
    rb = join_runbooks(*parts)
    if not rb:
        return ""
    head = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config", "prompts", "runbook.head.md")
    with open(head, encoding="utf-8") as f:
        return f.read().rstrip("\n") + "\n" + rb + "\n\n# ЗАДАЧА\n"


class Runbooks:
    def __init__(self, mapping: dict[str, str], base_dir: str):
        self.mapping = mapping or {}  # project -> путь к md
        self.base = base_dir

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
