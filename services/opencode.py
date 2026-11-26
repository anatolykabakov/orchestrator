"""Перенесён в services/engines/opencode.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.engines import opencode as _m

sys.modules[__name__] = _m
