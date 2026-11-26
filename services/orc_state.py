"""Перенесён в services/mcp/orc_state.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.mcp import orc_state as _m

sys.modules[__name__] = _m
