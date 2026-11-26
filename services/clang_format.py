"""Перенесён в services/vcs/clang_format.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.vcs import clang_format as _m

sys.modules[__name__] = _m
