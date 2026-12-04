"""infra — здоровье самого демона: selfcheck (тесты, бэг, версии пакетов) и netcheck (корп-сеть)."""

from orchestrator.agents.infra import (  # noqa: F401 — регистрация в реестре
    housekeeping,
    netcheck,
    selfcheck,
    session_archive,
    session_audit,
    session_review,
)
