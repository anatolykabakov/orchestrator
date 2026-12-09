"""services — руки оркестратора (подпакеты: bags, replay, vcs, conan, engines, mcp, integrations, aw, gitlab_api).

Короткие имена ниже — ленивые (PEP 562): `from orchestrator.core.services import FakeGitlab` грузит только свой модуль.
26.11 (ревью): фасад импортировал всё сразу — любой `from ...services import units` тянул GitLab, Jira, Mattermost,
opencode и vcs.repo. Новый код — импортом из подпакета напрямую."""

from __future__ import annotations

import importlib

_LAZY = {  # только то, что импортируют (27.11, ревью: 15 из 22 имён не звал никто)
    "FakeGitlab": ".fakes",
    "FakeJira": ".fakes",
    "FakeMattermost": ".fakes",
    "GitlabLive": ".gitlab_api.live",
    "precommit_fix": ".vcs.repo",
    "ensure_repo": ".vcs.repo",
    "repo_lock": ".vcs.repo",
    "RepoBusy": ".vcs.repo",
}

__all__ = list(_LAZY)


def __getattr__(name: str):
    mod = _LAZY.get(name)
    if mod is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(mod, __name__), name)
    globals()[name] = value  # следующий доступ — без __getattr__
    return value
