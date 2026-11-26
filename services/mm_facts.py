"""Перенесён в services/integrations/mm_facts.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.integrations import mm_facts as _m

sys.modules[__name__] = _m
