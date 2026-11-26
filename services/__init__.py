"""services — руки оркестратора (подпакеты: bags, replay, vcs, conan, engines, mcp, integrations, aw, gitlab_api).

Короткие имена ниже — ленивые (PEP 562): `from orchestrator.services import FakeGitlab` грузит только свой модуль.
26.11 (ревью): фасад импортировал всё сразу — любой `from ...services import units` тянул GitLab, Jira, Mattermost,
opencode и vcs.repo. Новый код — импортом из подпакета напрямую."""

from __future__ import annotations

import importlib

_LAZY = {
    "FakeGitlab": ".fakes",
    "FakeJira": ".fakes",
    "OpencodeService": ".engines.opencode",
    "FakeOpencode": ".engines.opencode",
    "Runbooks": ".runbooks",
    "join_runbooks": ".runbooks",
    "GitlabLive": ".gitlab_api.live",
    "JiraLive": ".integrations.jira",
    "MattermostLive": ".integrations.mattermost",
    "build_ok": ".vcs.repo",
    "lock_update": ".vcs.repo",
    "precommit_fix": ".vcs.repo",
    "stage_all": ".vcs.repo",
    "checkout_path": ".vcs.repo",
    "ensure_repo": ".vcs.repo",
    "fresh_worktree": ".vcs.repo",
    "git_authurl": ".vcs.repo",
    "push_branch": ".vcs.repo",
    "repo_lock": ".vcs.repo",
    "RepoBusy": ".vcs.repo",
    "GitService": ".vcs.git",
    "Worktree": ".vcs.git",
}

__all__ = list(_LAZY)


def __getattr__(name: str):
    mod = _LAZY.get(name)
    if mod is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(mod, __name__), name)
    globals()[name] = value  # следующий доступ — без __getattr__
    return value
