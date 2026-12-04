"""Подмена имени в задаче (agents/task — пакет: __init__, plan, land): implement ищет соседей в land, plan_turn — в plan."""

from unittest import mock

from orchestrator.agents import task as T
from orchestrator.agents.task import land as TL
from orchestrator.agents.task import plan as TP
from orchestrator.tests._patch import patch_in


def patch_task(name: str, new=mock.DEFAULT, **kw):
    return patch_in((T, TP, TL), name, new, **kw)
