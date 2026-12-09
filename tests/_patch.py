"""Один мок имени во всех модулях пакета, где оно есть: после нарезки (agents/task, core/services/replay) функции ищут
соседей и константы в своём модуле — mock.patch.object(фасад, …) подменял бы только реэкспорт."""

from unittest import mock


class patch_in:  # noqa: N801 — как mock.patch.object
    def __init__(self, modules, name: str, new=mock.DEFAULT, **kw):
        self.modules, self.name, self.new, self.kw, self._patches = modules, name, new, kw, []

    def __enter__(self):
        obj = self.new if self.new is not mock.DEFAULT else mock.MagicMock(**self.kw)
        for m in self.modules:
            if hasattr(m, self.name):
                p = mock.patch.object(m, self.name, obj)
                p.start()
                self._patches.append(p)
        return obj

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        self._patches = []
        return False

    start = __enter__  # как у mock.patch: p.start() / p.stop()

    def stop(self):
        self.__exit__()
