"""Перенесён в services/integrations/jira.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.integrations import jira as _m

sys.modules[__name__] = _m
