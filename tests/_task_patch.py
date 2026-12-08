"""Подмена имени в задаче (agents/task — пакет по стадиям): каждая стадия ищет соседей и константы в своём модуле."""

from unittest import mock

from orchestrator.agents import task as T
from orchestrator.agents.task import change, checkout, finish, land, one, plan, sub_bump, ticket
from orchestrator.tests._patch import patch_in

MODULES = (T, ticket, plan, checkout, change, land, sub_bump, finish, one)


def patch_task(name: str, new=mock.DEFAULT, **kw):
    return patch_in(MODULES, name, new, **kw)
