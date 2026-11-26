"""Перенесён в services/engines/claude_code.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.engines import claude_code as _m

sys.modules[__name__] = _m
