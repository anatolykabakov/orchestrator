"""Перенесён в services/integrations/mattermost.py. Заглушка старого пути: старые импорты (алиас того же модуля — подмена в тестах действует)."""
import sys

from orchestrator.services.integrations import mattermost as _m

sys.modules[__name__] = _m
