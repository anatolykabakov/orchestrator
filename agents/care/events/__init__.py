"""care.events — события: опросчик моей работы (watch), обработчики событий (handlers), пробуждение джоб (wake)."""

from orchestrator.agents.care.events import (  # noqa: F401 — регистрация в реестре
    handlers,
    wake,
    watch,
)
