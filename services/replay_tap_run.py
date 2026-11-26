"""Перенесён в services/replay/tap_run.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.replay import tap_run as _m

sys.modules[__name__] = _m
