"""Словарь триажа, решение по треду (Verdict) и итог MR за ход (Outcome) — общий вход правки, описания, ответов и отчёта."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field

from orchestrator.agents.shared import inbox
from orchestrator.agents.shared import split as splitter

FIX = "fix"


SPLIT = splitter.SPLIT  # вынести часть MR в отдельный MR (просьба ревьюера «резать»)


ELSEWHERE = "elsewhere"  # замечание в этом MR, правки — в других моих MR (кросс-репо, navigation!418 → lmb!182)
# словарь триажа общий со всеми входами (agents/shared/act.VERDICTS): «fixes» — правки в других моих MR; «elsewhere» —
# прежнее слово (кэш вердиктов fc.verdict.* за сутки)
ALIASES = {"fixes": ELSEWHERE}


ANSWER, HUMAN, IGNORE = inbox.ANSWER, inbox.HUMAN, inbox.IGNORE


@dataclass
class Verdict:
    """Решение триажа по одному треду. n — номер треда в ходе (с 1): по нему кодер отчитывается addressed / skipped."""

    verdict: str = HUMAN
    task: str = ""  # fix: точное задание кодеру
    reply: str = ""  # answer: ответ по существу
    why: str = ""  # human: почему мне
    deferred: str = ""  # что правка не закрывает — к обсуждению
    desc: str = ""  # задание ходу описания MR
    human: str = ""  # fixes: что из треда не правка
    elsewhere: list = field(default_factory=list)  # fixes / fix: правки в других моих MR [{mr, task}]
    mr_title: str = ""  # новое название MR по просьбе в треде (describe.retitle)
    ticket: dict = field(default_factory=dict)  # завести задачу на меня {summary, description, where}; key — заведена
    jira: dict = field(default_factory=dict)  # правка описания моего тикета {key, old, new} (agents/shared/ticket_desc)
    paths: list = field(default_factory=list)  # split: что выносить
    title: str = ""  # split
    body: str = ""  # split
    thread: dict = field(default_factory=dict, repr=False)
    n: int = 0

    def but(self, **kw) -> Verdict:
        return dataclasses.replace(self, **kw)

    def to_json(self) -> dict:
        """Для кэша вердиктов в ledger: без треда и номера (их даёт текущий ход)."""
        return {k: v for k, v in dataclasses.asdict(self).items() if k not in ("thread", "n")}

    @classmethod
    def of(cls, d: dict, thread: dict | None = None, n: int = 0) -> Verdict:
        known = {f.name for f in dataclasses.fields(cls)} - {"thread", "n"}
        return cls(**{k: v for k, v in d.items() if k in known}, thread=thread or {}, n=n)


@dataclass
class Outcome:
    """Итог MR за ход — общий вход описания, ответов по тредам и отчёта (n — номер треда с 1)."""

    status: str = (
        ""  # triaged | pushed | would_push | not_landed | env_failed | coder_failed | nothing_addressed (hold — reply.hold_mr)
    )
    sha: str = ""
    pushed: bool = False  # push посадки прошёл (сырой итог work.land)
    rebase: str = ""  # rebase на свежий target до правки: что вышло
    landed: bool = False  # правка реально в ветке (dry — зелёная)
    addressed: dict = field(default_factory=dict)  # n → что поправлено
    skipped: dict = field(default_factory=dict)  # n → почему кодер пропустил
    postponed: set = field(default_factory=set)  # n сверх лимита правок за ход
    splits: dict = field(default_factory=dict)  # n → итог разделения MR
    coder_failed: bool = False
    files: list = field(default_factory=list)  # файлы коммита правки (live)
    env_failed: str = ""  # сборка упала на среде (conan-профиль, сеть, диск) — правка не виновата, повтор позже
    desc_done: bool = False
