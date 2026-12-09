"""Подмена имени в replay (tool — фасад над common, stand, run, results, tap, ab, table): RUNS, STANDS и соседи — в своём модуле."""

from unittest import mock

from orchestrator.core.services.replay import ab, common, results, run, stand, table, tap, tool
from orchestrator.tests._patch import patch_in


def patch_replay(name: str, new=mock.DEFAULT, **kw):
    return patch_in((tool, common, stand, run, results, tap, ab, table), name, new, **kw)
