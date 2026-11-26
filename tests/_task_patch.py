"""Подмена имени в задаче (agents/task — пакет: __init__, plan, land) — один мок во всех модулях, где имя есть.

Функции задачи ищут соседей в своём модуле: implement — в land, plan_turn — в plan. `mock.patch.object(T, "x")`
подменял бы только реэкспорт в пакете."""

from unittest import mock

from orchestrator.agents import task as T
from orchestrator.agents.task import land as TL
from orchestrator.agents.task import plan as TP

MODULES = (T, TP, TL)


class patch_task:  # noqa: N801 — как mock.patch.object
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
