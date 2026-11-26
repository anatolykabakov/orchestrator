"""Перенесён в services/gitlab_api/live.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.gitlab_api import live as _m

sys.modules[__name__] = _m
