"""Перенесён в services/vcs/heavy.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.vcs import heavy as _m

sys.modules[__name__] = _m
