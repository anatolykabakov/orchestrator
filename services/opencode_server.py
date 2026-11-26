"""Перенесён в services/engines/opencode_server.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.engines import opencode_server as _m

sys.modules[__name__] = _m
