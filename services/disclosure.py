"""Подпись ИИ-ассистента на всём, что оркестратор публикует людям от имени пользователя, — по юзкейсу.

Под одним аккаунтом говорят несколько голосов: сам пользователь (без подписи) и ассистенты юзкейсов
(ревью, фикс комментов, чат, задача, пайплайн). Подпись — видимая строка-футер + невидимый тег роли
`<!-- orc:role:<роль> -->`. По тегу юзкейсы разводят реплики: ассистент правок отвечает людям, самому
пользователю (реплика без подписи) и ассистенту ревью; ассистент ревью сопровождает свои треды и видит
ответы автора/ассистента правок.

Ставится в сервисах на выходе (GitLab: треды, ревью, описание MR, общие комментарии; Jira; ответы в чате
Mattermost). Служебные уведомления в канал оркестратора — без подписи.
Видимый текст — ORC_AI_NOTE (шаблон с {role}; пустая строка — без видимой строки, тег остаётся).
"""

from __future__ import annotations

import os
import re

ROLES = {
    "review": "ИИ-ассистент ревью",
    "fix_comments": "ИИ-ассистент правок по ревью",
    "chat": "ИИ-ассистент (чат)",
    "task": "ИИ-ассистент задачи",
    "pipeline": "ИИ-ассистент пайплайна",
    "jira": "ИИ-ассистент задачи (Jira)",
    "assistant": "ИИ-ассистент",
}
DEFAULT = "🤖 _Ответ подготовлен: {role} · AI-generated_"
_TAG = "<!-- orc:role:{} -->"
_TAG_RE = re.compile(r"<!--\s*orc:role:([\w-]+)\s*-->")
_VISIBLE_RE = re.compile(r"Ответ подготовлен:\s*([^·_\n]+?)\s*·\s*AI-generated")
# метки до подписей по ролям — те же голоса
_LEGACY = (("<!-- orc:fix-comments -->", "fix_comments"), ("<!--qwen-agent-->", "chat"),
           ("<!--orc-review-closed-->", "review"))


def tag(role: str) -> str:
    return _TAG.format(role)


def footer(role: str = "assistant") -> str:
    tmpl = os.environ.get("ORC_AI_NOTE", DEFAULT).strip()
    return tmpl.format(role=ROLES.get(role, ROLES["assistant"])) if tmpl else ""


def role_of(body: str) -> str:
    """Роль ассистента по подписи; '' — подписи нет (написал человек). Тег — в GitLab; в Jira и
    Mattermost тега нет (виден текстом) — там по видимому футеру «Ответ подготовлен: <роль>»."""
    m = _TAG_RE.search(body or "")
    if m:
        return m.group(1)
    legacy = next((r for mark_, r in _LEGACY if mark_ in (body or "")), "")
    if legacy:
        return legacy
    v = _VISIBLE_RE.search(body or "")
    if v:
        return next((r for r, txt in ROLES.items() if txt == v.group(1).strip()), "assistant")
    return ""


def voice(author: str, body: str, me: str) -> str:
    """Кто сказал: чужой username; «me» — пользователь сам; «ai:<роль>» — ассистент под его аккаунтом."""
    if author != me:
        return author
    r = role_of(body)
    return f"ai:{r}" if r else "me"


def is_ai(body: str) -> bool:
    return bool(role_of(body))


def mark(text: str, role: str = "assistant", hidden: bool = True) -> str:
    """Текст + подпись роли в конце; повторно не ставится (описание MR обновляется).
    hidden=False — без невидимого тега: Jira и Mattermost HTML-комментарий не скрывают, а показывают
    текстом; голоса по тегу разводятся только в GitLab."""
    f = footer(role)
    # уже подписано — только новым тегом роли или видимым футером; старые метки (<!-- orc:fix-comments -->
    # и др.) подписью не считаются: с ними ответ уходил без футера и без тега
    if not text or _TAG_RE.search(text) or (f and f in text):
        return text
    tail = (f + ("\n" if hidden else "") if f else "") + (tag(role) if hidden else "")
    return text.rstrip() + "\n\n" + tail if tail else text
