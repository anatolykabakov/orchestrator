"""GitService — git для правок орхестратора (паттерн orchestra autofix).

Два режима: `worktree_at_branch` — одноразовый worktree на ветке MR (детерминированные правки,
напр. lint-fix; `temporary()` выбрасывает его на выходе); `prepared_checkout` — базовый чекаут на
ветке MR для opencode-кодера (он резолвит правки в базу, внешний worktree его не изолирует). push —
с `--force-with-lease` на fetched-sha (чужой пуш в ветку не затираем). Доступ как `ctx.services.git`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass

from .repo import ensure_repo, git_authurl


@dataclass
class Worktree:
    path: str  # каталог worktree (там работает opencode)
    branch: str  # временная локальная ветка worktree
    repo: str  # базовый чекаут-репо (его object store делим)
    project: str = ""  # group/proj — для authurl при push
    remote_sha: str = ""  # tip ветки MR на момент fetch — для --force-with-lease


def _run(args, cwd=None, timeout=600):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout)


class GitService:
    def __init__(self, settings, gitlab, log=None, root: str = "~/.cache/orc_worktrees"):
        self.settings = settings
        self.gitlab = gitlab
        self.log = log
        self.root = os.path.realpath(os.path.expanduser(root))

    def _git(self, wt, *args, timeout=600):
        return _run(["git", "-C", wt, *args], timeout=timeout)

    def rev_parse(self, wt, ref) -> str:
        return self._git(wt, "rev-parse", ref).stdout.strip()

    def dirty(self, wt) -> bool:
        return bool(self._git(wt, "status", "--porcelain").stdout.strip())

    def worktree_at_branch(
        self, project: str, source_branch: str, target_branch: str, name: str
    ) -> "Worktree | None":
        """Свежий worktree на ветке MR (fetch source+target), object store — от базового чекаута."""
        base = ensure_repo(self.settings, self.gitlab, project, source_branch, self.log)
        if not base:
            return None
        remote = git_authurl(self.gitlab, project)
        wbranch = "orc/fix-" + name.replace("/", "-")
        fetch = _run(
            [
                "git",
                "-C",
                base,
                "fetch",
                remote or "origin",
                f"+refs/heads/{source_branch}:refs/heads/{wbranch}",
                f"+refs/heads/{target_branch}:refs/remotes/origin/{target_branch}",
            ]
        )
        if fetch.returncode != 0:
            if self.log:
                self.log.info(f"git fetch {project} упал: {(fetch.stderr or '')[:160]}")
            return None
        path = os.path.join(self.root, name.replace("/", "-"))
        shutil.rmtree(path, ignore_errors=True)
        os.makedirs(self.root, exist_ok=True)
        add = _run(["git", "-C", base, "worktree", "add", "--quiet", "--force", path, wbranch])
        if add.returncode != 0:
            if self.log:
                self.log.info(f"git worktree add упал: {(add.stderr or '')[:160]}")
            return None
        self._git(path, "config", "user.email", "orc@atom.team")
        self._git(path, "config", "user.name", "orchestrator")
        return Worktree(
            path=path,
            branch=wbranch,
            repo=base,
            project=project,
            remote_sha=self.rev_parse(path, "HEAD"),
        )

    def commit_all(self, wt: "Worktree", message: str) -> list[str]:
        """Закоммитить правку в worktree (opencode не коммитит). [] если править нечего."""
        if not self.dirty(wt.path):
            return []
        self._git(wt.path, "add", "-A")
        self._git(wt.path, "commit", "-q", "-m", message, "--no-verify")
        return self._git(wt.path, "diff", "--name-only", "HEAD~1..HEAD").stdout.split()

    def push_with_lease(self, wt: "Worktree", source_branch: str) -> bool:
        """Запушить worktree в ветку MR с --force-with-lease на fetched-sha (чужой пуш не затираем)."""
        remote = git_authurl(self.gitlab, wt.project) or "origin"
        args = ["git", "-C", wt.path, "push"]
        if wt.remote_sha:
            args.append(f"--force-with-lease=refs/heads/{source_branch}:{wt.remote_sha}")
        args += [remote, f"HEAD:refs/heads/{source_branch}"]
        r = _run(args)
        if r.returncode != 0 and self.log:
            self.log.info(f"push упал: {(r.stderr or r.stdout)[:160]}")
        return r.returncode == 0

    def prepared_checkout(self, project: str, source_branch: str) -> "Worktree | None":
        """Базовый чекаут, поставленный ensure_repo на ветку MR и очищенный (checkout -- ., fetch,
        checkout -B branch FETCH_HEAD). opencode резолвит правки кодера в базу (наш git-worktree от
        неё шарит .git и не изолирует), поэтому кодер работает ПРЯМО здесь; commit/push из базы.
        Не одноразовый — teardown не нужен, следующий ensure_repo снова почистит."""
        base = ensure_repo(self.settings, self.gitlab, project, source_branch, self.log)
        if not base:
            return None
        self._git(base, "config", "user.email", "orc@atom.team")
        self._git(base, "config", "user.name", "orchestrator")
        return Worktree(
            path=base,
            branch=source_branch,
            repo=base,
            project=project,
            remote_sha=self.rev_parse(base, "HEAD"),
        )

    def remove_worktree(self, wt: "Worktree") -> None:
        self._git(wt.repo, "worktree", "remove", "--force", wt.path)
        shutil.rmtree(wt.path, ignore_errors=True)
        self._git(wt.repo, "branch", "-D", wt.branch)

    @contextmanager
    def temporary(self, wt: "Worktree"):
        """`with git.temporary(wt):` — гарантированный teardown worktree на любом выходе."""
        try:
            yield wt
        finally:
            self.remove_worktree(wt)
