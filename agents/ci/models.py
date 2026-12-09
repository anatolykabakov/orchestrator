"""Итог хода по MR (Outcome): какой шаг доводки сделан — общий вход результата и итога прогона."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Outcome:
    """Сделанный шаг доводки MR; status — имя шага: subfollow | subdrift | rebase | merge | bump | play | retry_job |
    ask_retry | retry | lock-update | style-apply | lint-fix | common_failure | code-fix."""

    mr: str
    status: str
    pushed: bool = False
    files: list | None = None  # что легло в push (lint-fix, code-fix)
    why: str = ""  # common_failure: где ещё та же джоба красная

    def result(self) -> dict:
        r = {"mr": self.mr, "status": self.status, "actions": [self.status], "diagnose_steps": 0, "pushed": self.pushed}
        if self.files is not None:
            r["files"] = self.files
        if self.why:
            r["why"] = self.why
        return r
