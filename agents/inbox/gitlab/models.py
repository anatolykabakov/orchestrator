"""Словарь триажа тредов и итог правки за ход (Outcome) — общий вход описания, ответов и отчёта."""

from __future__ import annotations

from dataclasses import dataclass, field

from orchestrator.agents.inbox import core
from orchestrator.agents.inbox import split as splitter

FIX = "fix"


SPLIT = splitter.SPLIT  # вынести часть MR в отдельный MR (просьба ревьюера «резать»)


ELSEWHERE = "elsewhere"  # замечание в этом MR, правки — в других моих MR (кросс-репо, navigation!418 → lmb!182)
# словарь триажа общий со всеми входами (inbox/act.VERDICTS): «fixes» — правки в других моих MR; «elsewhere» —
# прежнее слово (кэш вердиктов fc.verdict.* за сутки)
ALIASES = {"fixes": ELSEWHERE}


ANSWER, HUMAN, IGNORE = core.ANSWER, core.HUMAN, core.IGNORE


@dataclass
class Outcome:
    """Итог MR за ход — общий вход описания, ответов по тредам и отчёта (n — номер треда с 1)."""

    status: str = (
        ""  # triaged | pushed | would_push | not_landed | env_failed | coder_failed | nothing_addressed (hold — reply.hold_mr)
    )
    sha: str = ""
    pushed: bool = False  # push посадки прошёл (сырой итог work.land)
    landed: bool = False  # правка реально в ветке (dry — зелёная)
    addressed: dict = field(default_factory=dict)  # n → что поправлено
    skipped: dict = field(default_factory=dict)  # n → почему кодер пропустил
    postponed: set = field(default_factory=set)  # n сверх лимита правок за ход
    splits: dict = field(default_factory=dict)  # n → итог разделения MR
    coder_failed: bool = False
    files: list = field(default_factory=list)  # файлы коммита правки (live)
    env_failed: str = ""  # сборка упала на среде (conan-профиль, сеть, диск) — правка не виновата, повтор позже
    desc_done: bool = False
