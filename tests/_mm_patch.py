"""Подмена имени в чате MM (inbox/mm — ядро и реэкспорт; mm_base, mm_context, mm_actions, mm_work — по задачам)."""

from unittest import mock

from orchestrator.agents.inbox import mm, mm_actions, mm_base, mm_context, mm_work
from orchestrator.tests._patch import patch_in


def patch_mm(name: str, new=mock.DEFAULT, **kw):
    return patch_in((mm, mm_base, mm_context, mm_actions, mm_work), name, new, **kw)
