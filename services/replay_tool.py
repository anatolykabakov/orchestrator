"""Перенесён в services/replay/tool.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.replay import tool as _m

sys.modules[__name__] = _m
