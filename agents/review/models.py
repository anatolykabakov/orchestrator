"""Словарь ревью, замечание (Finding) и итог MR за проход (Outcome) — общий вход публикации, апрува и отчёта."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field

CLOSERS = ("resolved", "clarified", "withdraw")
CLOSING = {"resolved": "Ок, вижу — поправлено.", "clarified": "Ок, принято.", "withdraw": "Согласен, снимаю."}
CLOSED_TAG = "<!--orc-review-closed-->"
CLEAN = "Посмотрел — замечаний нет, пайплайн зелёный. Апрувлю."
THREADS_CLOSED = "Все мои замечания закрыты, пайплайн зелёный. Апрувлю."
CRITICAL, NIT = "critical", "nit"


@dataclass
class Finding:
    """Замечание после фильтра: critical | nit; line — строка диффа (0 — общий комментарий с файлом)."""

    severity: str
    file: str
    line: int
    comment: str

    def but(self, **kw) -> Finding:
        return dataclasses.replace(self, **kw)


@dataclass
class Outcome:
    """Итог прохода по MR. mode: review — первое ревью, followup — сопровождение."""

    mr: str
    mode: str
    status: str = ""  # approved | commented | blocked | threads | clean | quiet
    findings: list[Finding] = field(default_factory=list)
    posted: int = 0
    closed: int = 0
    replied: int = 0
    handed: int = 0
    approval: str = ""  # approved | dry | ''
    links: dict = field(default_factory=lambda: {"posted": [], "closed": [], "replied": []})  # id нот — ссылки

    def result(self) -> dict:
        return {
            "mr": self.mr,
            "mode": self.mode,
            "status": self.status,
            "findings": [dataclasses.asdict(f) for f in self.findings],
            "posted": self.posted,
            "closed": self.closed,
            "replied": self.replied,
            "handed": self.handed,
            "approval": self.approval,
        }
