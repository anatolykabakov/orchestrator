"""infra — здоровье самого демона: selfcheck (тесты, бэг, версии пакетов) и netcheck (корп-сеть)."""

from orchestrator.agents.infra import housekeeping, netcheck, selfcheck, session_audit, session_review  # noqa: F401 — регистрация в реестре
