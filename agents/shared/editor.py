"""Редактор перед публикацией: короткий ход «перепиши для человека» для всего, что бот пишет коллегам.

21.11 (по сравнению с orchestra, где каждая находка и ответ в треде проходят editor-модель): тексты qwen уходили
как есть — пути /workspace/…, «ход починки», «не пушу; патч правки…», внутренние слова. Теперь каждый текст в
GitLab (ответы в тредах, замечания ревью, общие комментарии, описание MR) и Jira (комментарии) перед меткой ИИ
проходит ход редактора (config/prompts/editor.md) — отдельная чистая сессия, приоритетный слот модели (не ждёт
тяжёлых ходов).

Факты не трогаются: ссылки, `код`, path:line, !N / тикеты, sha, числа и HTML/Jira-метки из исходника обязаны
остаться в ответе дословно — иначе публикуется исходный текст. Сбой, таймаут, пустой или раздутый ответ — тоже
исходный текст: редактор не может помешать публикации.
"""

from __future__ import annotations

import re

from orchestrator.agents.shared import prompts

# что обязано сохраниться дословно (локальные пути /workspace, /home, var/traces — можно убрать)
_KEEP = [
    re.compile(r"https?://[^\s)\]>]+"),
    re.compile(r"```.*?```", re.S),
    re.compile(r"`[^`\n]+`"),
    re.compile(r"<!--.*?-->", re.S),
    re.compile(r"\{(?:anchor|noformat|code)[^}]*\}"),
    re.compile(r"\b[\w.-]+(?:/[\w.-]+)+![0-9]+"),  # проект!N
    re.compile(r"(?<![\w/])![0-9]+\b"),  # !N
    re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b"),  # тикет
    re.compile(r"\b[0-9a-f]{8,40}\b"),  # sha
    re.compile(r"\b\d+(?:[.,]\d+)?\b"),  # числа
]
_LOCAL = re.compile(r"^(?:/workspace|/home|/tmp|var/traces|~/)")


_LOCAL_ANY = re.compile(r"(?:/workspace|/home|/tmp|~/)\S*|var/traces/\S*")


def facts(text: str) -> list[str]:
    """Токены исходника, которые должны остаться в ответе редактора (служебные пути и числа в них — не факты)."""
    text = _LOCAL_ANY.sub(" ", text)
    out = []
    for rx in _KEEP:
        for m in rx.finditer(text):
            tok = m.group(0)
            inner = tok.strip("`")
            if _LOCAL.match(inner) or _LOCAL.match(tok):
                continue  # служебный путь — редактор может его убрать
            out.append(tok)
    return out


def _unfence(text: str) -> str:
    t = (text or "").strip()
    m = re.fullmatch(r"```(?:\w+)?\n(.*)\n```", t, re.S)
    return m.group(1).strip() if m else t


def make(settings, engine):
    """→ polish(text, where) -> str для services.disclosure (None — редактор выключен)."""
    cfg = settings.get("editor", {}) or {}
    if not cfg.get("enabled", True) or engine is None:
        return None
    where_ok = set(cfg.get("where", ["gitlab", "jira"]))
    min_chars, max_chars = int(cfg.get("min_chars", 160)), int(cfg.get("max_chars", 6000))
    timeout = int(cfg.get("timeout_s", 300))

    def polish(text: str, where: str) -> str:
        if where not in where_ok or not (min_chars <= len(text) <= max_chars):
            return text
        from orchestrator.core import slots

        try:
            with slots.priority(True):  # короткий ход — второй слот, не ждёт тяжёлых
                out = _unfence(
                    engine.ask(
                        prompts.render(
                            "editor.polish",
                            where="Jira (wiki-разметка)" if where == "jira" else "GitLab (markdown)",
                            text=text,
                        ),
                        timeout=timeout,
                    )
                )
        except Exception:  # noqa: BLE001 — редактор не мешает публикации
            return text
        if not out or len(out) > len(text) * 1.3 + 200:
            return text
        if any(tok not in out for tok in facts(text)):
            return text  # потерял ссылку / путь:строку / число — публикуем исходник
        return out

    return polish
