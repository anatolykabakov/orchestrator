"""Перенесён в services/vcs/repo.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.vcs import repo as _m

sys.modules[__name__] = _m
