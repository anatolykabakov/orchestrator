"""Пометка «ответ дан ИИ-ассистентом» на всём, что оркестратор публикует людям от имени пользователя.

Ставится в сервисах на выходе (GitLab: ответы в тредах, комментарии ревью, описание MR; Jira:
комментарии; Mattermost: ответы в чате) — любой юзкейс получает её без своей логики. Уведомления
в собственный канал оркестратора (runner, digest, netcheck) — служебные, без пометки.
Текст меняется переменной окружения ORC_AI_NOTE (пустая строка — выключить).
"""

from __future__ import annotations

import os

DEFAULT = "🤖 _Ответ подготовлен ИИ-ассистентом · AI-generated_"


def note() -> str:
    return os.environ.get("ORC_AI_NOTE", DEFAULT).strip()


def mark(text: str) -> str:
    """Текст + пометка отдельной строкой в конце; повторно не добавляется (описание MR обновляется)."""
    n = note()
    if not n or not text or n in text:
        return text
    return text.rstrip() + "\n\n" + n
