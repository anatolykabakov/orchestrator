"""Подмена имени в replay (tool — фасад над common, stand, run, results, tap, ab, table) — один объект во всех модулях,
где имя есть: функции ищут соседей и константы (RUNS, STANDS) в своём модуле."""

from unittest import mock

from orchestrator.services.replay import ab, common, results, run, stand, table, tap, tool

MODULES = (tool, common, stand, run, results, tap, ab, table)


class patch_replay:  # noqa: N801 — как mock.patch.object
    def __init__(self, name: str, new=mock.DEFAULT, **kw):
        self.name, self.new, self.kw, self._patches = name, new, kw, []

    def __enter__(self):
        obj = self.new if self.new is not mock.DEFAULT else mock.MagicMock(**self.kw)
        for m in MODULES:
            if hasattr(m, self.name):
                p = mock.patch.object(m, self.name, obj)
                p.start()
                self._patches.append(p)
        return obj

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False
