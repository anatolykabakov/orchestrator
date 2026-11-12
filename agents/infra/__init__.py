"""infra — здоровье самого демона: selfcheck (тесты, бэг, версии пакетов) и netcheck (корп-сеть)."""

from . import netcheck, selfcheck  # noqa: F401 — регистрация в реестре
