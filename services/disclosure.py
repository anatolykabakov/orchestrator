"""Подпись ИИ-ассистента на всём, что оркестратор публикует людям от имени пользователя, — по юзкейсу.

Под одним аккаунтом говорят несколько голосов: сам пользователь (без подписи) и ассистенты юзкейсов
(ревью, фикс комментов, чат, задача, пайплайн). Подпись — «🤖: » в начале + невидимая метка роли: GitLab —
`<!-- orc:role:<роль> -->`, Jira — `{anchor:orc-role-<роль>}`, Mattermost — без метки (роль там не нужна). По тегу юзкейсы разводят реплики: ассистент правок отвечает людям, самому
пользователю (реплика без подписи) и ассистенту ревью; ассистент ревью сопровождает свои треды и видит
ответы автора/ассистента правок.

Ставится в сервисах на выходе (GitLab: треды, ревью, описание MR, общие комментарии; Jira; ответы в чате
Mattermost). Служебные уведомления в канал оркестратора — без подписи.
Прежний футер «🤖 _Ответ подготовлен: <роль> · AI-generated_» в конце — по-прежнему распознаётся.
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
PREFIX = "🤖: "  # видимая подпись — в начале ответа
DEFAULT = "🤖 _Ответ подготовлен: {role} · AI-generated_"  # прежний футер: только чтобы узнавать старые реплики
_TAG = "<!-- orc:role:{} -->"
_TAG_RE = re.compile(r"<!--\s*orc:role:([\w-]+)\s*-->")
_ANCHOR = "{{anchor:orc-role-{}}}"  # Jira: макрос рендерится пустым <a name>, в сыром тексте роль видна
_ANCHOR_RE = re.compile(r"\{anchor:orc-role-([\w-]+)\}")
_VISIBLE_RE = re.compile(r"Ответ подготовлен:\s*([^·_\n]+?)\s*·\s*AI-generated")
# метки до подписей по ролям — те же голоса
_LEGACY = (
    ("<!-- orc:fix-comments -->", "fix_comments"),
    ("<!--qwen-agent-->", "chat"),
    ("<!--orc-review-closed-->", "review"),
)
# текст начинается блоком разметки (заголовок, таблица, список, код, h3. Jira) — подпись отдельной строкой
_BLOCK_START = re.compile(r"^(#|\||```|[-*>] |\d+[.)] |h\d\. |\{code|\{noformat)")


def tag(role: str) -> str:
    return _TAG.format(role)


def footer(role: str = "assistant") -> str:
    """Прежний текст футера (ORC_AI_NOTE) — для старых реплик; новые подписываются PREFIX в начале."""
    tmpl = os.environ.get("ORC_AI_NOTE", DEFAULT).strip()
    return tmpl.format(role=ROLES.get(role, ROLES["assistant"])) if tmpl else ""


def role_of(body: str) -> str:
    """Роль ассистента по подписи; '' — подписи нет (написал человек). Тег — в GitLab; в Jira и
    Mattermost тега нет (виден текстом) — там по видимому футеру «Ответ подготовлен: <роль>»."""
    m = _TAG_RE.search(body or "") or _ANCHOR_RE.search(body or "")
    if m:
        return m.group(1)
    legacy = next((r for mark_, r in _LEGACY if mark_ in (body or "")), "")
    if legacy:
        return legacy
    v = _VISIBLE_RE.search(body or "")
    if v:
        return next((r for r, txt in ROLES.items() if txt == v.group(1).strip()), "assistant")
    return "assistant" if (body or "").lstrip().startswith(PREFIX.strip()) else ""  # Mattermost: только префикс


def voice(author: str, body: str, me: str) -> str:
    """Кто сказал: чужой username; «me» — пользователь сам; «ai:<роль>» — ассистент под его аккаунтом."""
    if author != me:
        return author
    r = role_of(body)
    return f"ai:{r}" if r else "me"


def is_ai(body: str) -> bool:
    return bool(role_of(body))


POLISH = None  # callable(text, where) -> text: проход редактора перед публикацией (agents/editor.make)


def mark(text: str, role: str = "assistant", where: str = "gitlab") -> str:
    """«🤖: » в начале + метка роли: GitLab — невидимый тег <!-- orc:role:… --> в конце, Jira — пустой макрос
    {anchor:orc-role-…} (HTML-комментарий Jira показала бы текстом), Mattermost — без метки: там нужно только
    «ассистент или человек», роль не нужна. По метке голоса разводятся: ассистент правок отвечает людям, мне и
    ассистенту ревью; ревью видит ответы на свои треды; задача находит свой комментарий в тикете.
    Повторно не ставится (описание MR / комментарий обновляются)."""
    if not text:
        return text
    t = text.strip()
    if _TAG_RE.search(t) or _ANCHOR_RE.search(t) or t.startswith(PREFIX.strip()):
        return text
    if POLISH is not None:  # редактор перед публикацией (agents/editor; ставит bootstrap)
        t = (POLISH(t, where) or t).strip()
    head = PREFIX.rstrip() + "\n\n" if _BLOCK_START.match(t) else PREFIX
    tail = {"gitlab": "\n\n" + tag(role), "jira": "\n" + _ANCHOR.format(role)}.get(where, "")
    return head + t + tail


def plain(body: str) -> str:
    """Текст реплики без подписи и меток (новых и прежних) — для журнала решений и сверки «что заявили»."""
    t = re.sub(r"<!--.*?-->", "", body or "", flags=re.S)
    t = _ANCHOR_RE.sub("", t).split("\n\n🤖")[0].strip()
    return t[len(PREFIX.strip()) :].strip() if t.startswith(PREFIX.strip()) else t
