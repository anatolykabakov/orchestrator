"""Общие тестовые заглушки: движок модели из лямбд — с необязательным интерфейсом сессий EngineBase (label/archive/
delete), чтобы код звал их без hasattr (02.12)."""

from orchestrator.services.engines.base import EngineBase


class StubEngine(EngineBase):
    """StubEngine(run=…, run_json=…) — методы хода из аргументов, остальное — EngineBase."""

    def __init__(self, **methods):
        for name, fn in methods.items():
            setattr(self, name, fn)
