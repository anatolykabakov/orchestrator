"""Перенесён в services/bags/fitness.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.bags import fitness as _m

sys.modules[__name__] = _m
