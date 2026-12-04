"""Общие тестовые заглушки: движок модели из лямбд — с необязательным интерфейсом сессий EngineBase (label/archive/
delete), чтобы код звал их без hasattr (02.12)."""

from types import SimpleNamespace

from orchestrator.services.engines.base import EngineBase


def gitlab(**methods):
    """FakeGitlab([]) с подменёнными методами/атрибутами: вместо неполного SimpleNamespace(open_mrs=…) — остальной
    интерфейс GitlabLive есть (код зовёт его без hasattr)."""
    from orchestrator.services.fakes import FakeGitlab

    g = FakeGitlab([])
    for name, value in methods.items():
        setattr(g, name, value)
    return g


def services(**over):
    """Полный набор сервисов ctx.services: по умолчанию заглушки (FakeGitlab/FakeJira/FakeMattermost/StubEngine),
    тест подменяет нужное. Код зовёт сервисы без getattr(..., None) — сервис всегда есть (02.12)."""
    from orchestrator.services.fakes import FakeGitlab, FakeJira, FakeMattermost

    rb = SimpleNamespace(item=lambda n: ("", "", "", ""))
    base = dict(
        gitlab=FakeGitlab([]),
        jira=FakeJira([]),
        mattermost=FakeMattermost(),
        opencode=StubEngine(),
        claude=None,
        git=None,
        runbooks=rb,
        usecase_runbooks=rb,
    )
    base.update(over)
    return SimpleNamespace(**base)


class StubEngine(EngineBase):
    """StubEngine(run=…, run_json=…) — методы хода из аргументов, остальное — EngineBase."""

    def __init__(self, **methods):
        for name, fn in methods.items():
            setattr(self, name, fn)
