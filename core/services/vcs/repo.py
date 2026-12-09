"""ensure_repo — рабочее дерево на ветке MR для пишущих джоб (gitlab-comments/fix-pipeline).

Все репы живут в workspace (~/atom/<имя>, или явный путь из settings.checkouts): есть —
fetch+checkout ветки MR в ней (тёплый build-кеш); нет — полный клон туда же. Сеть — HTTPS+PAT
через `-c url…insteadOf` на команду (в контейнере нет SSH), PAT в конфиг репы не пишется.

Всегда возвращает дерево, ВЫВЕРЕННОЕ на ветке MR (дефолтные ветки у нас не
стандартизированы — navigation=dev, adcu/lmb=master — и могут устареть). None — если
не удалось.

Модули: `run` (запуск git и команд с границей времени), `build_gate` (verify-гейт сборки, логи, lock,
land_check), `worktree` (рабочее дерево: stage/discard/патчи, чужие untracked), `net` (push и сеть, PAT),
`checkout` (клоны и worktree демона, лок репы). Этот модуль — фасад прежних имён.
"""

from __future__ import annotations

import importlib

_WHERE = {
    "_safe": "run",
    "_ENV": "run",
    "git": "run",
    "run_git": "run",
    "git_out": "run",
    "git_ok": "run",
    "_run": "run",
    "_bounded": "run",
    "lock_update": "build_gate",
    "_VERIFY_DIR": "build_gate",
    "_conan_with_tests": "build_gate",
    "verify_cmd": "build_gate",
    "build_ok": "build_gate",
    "BUILD_INFRA": "build_gate",
    "INFRA_PREFIX": "build_gate",
    "_LAST_INFRA": "build_gate",
    "_LAST_TIMEOUT": "build_gate",
    "infra_failure": "build_gate",
    "_LAST_LOG": "build_gate",
    "red_excerpt": "build_gate",
    "red_reason": "build_gate",
    "last_build_log": "build_gate",
    "last_build_log_path": "build_gate",
    "_save_build_log": "build_gate",
    "precommit_fix": "build_gate",
    "touched_locks": "build_gate",
    "_DEPS": "build_gate",
    "needs_lock_update": "build_gate",
    "_INREPO": "build_gate",
    "lock_dep": "build_gate",
    "LOCK_BY_CI": "build_gate",
    "lock_by_ci": "build_gate",
    "land_check": "build_gate",
    "build_configured": "build_gate",
    "_FOREIGN": "worktree",
    "_gitdir": "worktree",
    "remember_foreign": "worktree",
    "stage_all": "worktree",
    "reset_submodules": "worktree",
    "discard": "worktree",
    "save_patch": "worktree",
    "dry_patch": "worktree",
    "git_authurl": "net",
    "push_branch": "net",
    "_auth": "net",
    "_NET_ERR": "net",
    "_HOST": "net",
    "git_net": "net",
    "_git_net": "net",
    "_set_identity": "checkout",
    "_ws": "checkout",
    "_origin_is": "checkout",
    "checkout_path": "checkout",
    "daemon_path": "checkout",
    "_link_ignored": "checkout",
    "abort_unfinished": "checkout",
    "_OWN_MARK": "checkout",
    "_mark_own": "checkout",
    "_is_own": "checkout",
    "ensure_repo": "checkout",
    "fresh_worktree": "checkout",
    "RepoBusy": "checkout",
    "_held": "checkout",
    "repo_lock": "checkout",
}


def __getattr__(name: str):
    """Прежнее имя → модуль, где оно живёт теперь; поиск при каждом обращении, так что подмена в тестах
    (mock.patch на модуле, где имя используется) видна и через фасад."""
    mod = _WHERE.get(name)
    if mod is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(f"orchestrator.core.services.vcs.{mod}"), name)


def __dir__():
    return sorted(set(globals()) | set(_WHERE))
