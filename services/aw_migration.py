"""Перенесён в services/aw/migration.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.aw import migration as _m

sys.modules[__name__] = _m
