"""Перенесён в services/bags/read.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.bags import read as _m

sys.modules[__name__] = _m
