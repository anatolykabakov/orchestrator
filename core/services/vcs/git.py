"""GitService — git для правок оркестратора.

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

from orchestrator.core.services.vcs.repo import ensure_repo, git_authurl, git_net, stage_all
from orchestrator.core.services.vcs.repo import git as run_git
from orchestrator.core.services.identity import git_author


@dataclass
class Worktree:
    path: str  # каталог worktree (там работает opencode)
    branch: str  # временная локальная ветка worktree
    repo: str  # базовый чекаут-репо (его object store делим)
    project: str = ""  # group/proj — для authurl при push
    remote_sha: str = ""  # tip ветки MR на момент fetch — для --force-with-lease


LOCKFILES = ("conan.lock", "*.lock", "package-lock.json", "uv.lock", "poetry.lock")


def _is_lockfile(path: str, patterns) -> bool:
    import fnmatch

    return any(fnmatch.fnmatch(os.path.basename(path), p) for p in patterns)


def _merge_lockfile(repo: str, path: str, patterns) -> bool:
    """Конфликтный lockfile → трёхстороннее слияние текста из стадий индекса; чисто и (для JSON)
    валидно — пишем результат. False — не lockfile или не сливается чисто."""
    import fnmatch
    import json as _json
    import tempfile

    if not any(fnmatch.fnmatch(os.path.basename(path), p) for p in patterns):
        return False
    stages = []
    for n in (2, 1, 3):  # ours (target), base, theirs (коммит ветки)
        r = run_git(repo, "show", f":{n}:{path}", timeout=600)
        if r.returncode != 0:
            return False
        stages.append(r.stdout)
    with tempfile.TemporaryDirectory() as d:
        files = []
        for name, text in zip(("ours", "base", "theirs"), stages):
            f = os.path.join(d, name)
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(text)
            files.append(f)
        r = _run(["git", "merge-file", "-p", *files])
    if r.returncode != 0:  # >0 — число конфликтов, <0 — ошибка
        return False
    merged = r.stdout
    if merged.lstrip().startswith(("{", "[")):
        try:
            _json.loads(merged)
        except ValueError:
            return False
    with open(os.path.join(repo, path), "w", encoding="utf-8") as fh:
        fh.write(merged)
    return True


def _run(args, cwd=None, timeout=600):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout)


class GitService:
    def __init__(self, settings, gitlab, log=None, root: str = "~/.cache/orc_worktrees"):
        self.settings = settings
        self.gitlab = gitlab
        self.log = log
        self.root = os.path.realpath(os.path.expanduser(root))

    def _git(self, wt, *args, timeout=600):
        return run_git(wt, *args, timeout=timeout)

    def rev_parse(self, wt, ref) -> str:
        return self._git(wt, "rev-parse", ref).stdout.strip()

    def dirty(self, wt) -> bool:
        return bool(self._git(wt, "status", "--porcelain").stdout.strip())

    def worktree_at_branch(self, project: str, source_branch: str, target_branch: str, name: str) -> "Worktree | None":
        """Свежий worktree на ветке MR (fetch source+target), object store — от базового чекаута."""
        base = ensure_repo(self.settings, self.gitlab, project, source_branch, self.log)
        if not base:
            return None
        remote = git_authurl(self.gitlab, project)
        wbranch = "orc/fix-" + name.replace("/", "-")
        path = os.path.join(self.root, name.replace("/", "-"))
        # 27.11 (ревью): worktree, оставшийся после падения демона, держит ветку wbranch вычеканной — fetch в неё
        # отказывал навсегда («git fetch упал» каждый прогон). Сначала убрать его и мёртвые записи worktree.
        shutil.rmtree(path, ignore_errors=True)
        run_git(base, "worktree", "prune", timeout=600)
        fetch = git_net(
            [
                "git",
                "-C",
                base,
                "fetch",
                remote or "origin",
                f"+refs/heads/{source_branch}:refs/heads/{wbranch}",
                f"+refs/heads/{target_branch}:refs/remotes/origin/{target_branch}",
            ],
            log=self.log,
            what=f"fetch {project}",
        )
        if fetch.returncode != 0:
            if self.log:
                self.log.info(f"git fetch {project} упал: {(fetch.stderr or '')[:160]}")
            return None
        os.makedirs(self.root, exist_ok=True)
        add = run_git(base, "worktree", "add", "--quiet", "--force", path, wbranch, timeout=600)
        if add.returncode != 0:
            if self.log:
                self.log.info(f"git worktree add упал: {(add.stderr or '')[:160]}")
            return None
        name, email = git_author()
        self._git(path, "config", "user.email", email)
        self._git(path, "config", "user.name", name)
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
        stage_all(wt.path)
        # файлы — из индекса ДО коммита; коммит — с проверкой кода возврата и нового HEAD: «nothing to
        # commit» (изменён только сабмодуль/исключённый путь) иначе выдавал файлы ПРОШЛОГО коммита — и
        # дальше «Поправил в <старый sha>» в тред (ревью кода, H2)
        files = self._git(wt.path, "diff", "--cached", "--name-only").stdout.split()
        if not files:
            return []
        before = self.rev_parse(wt.path, "HEAD")
        r = self._git(wt.path, "commit", "-q", "-m", message, "--no-verify")
        if r.returncode != 0 or self.rev_parse(wt.path, "HEAD") == before:
            if self.log:
                self.log.warn(f"git commit не прошёл: {(r.stderr or r.stdout or '')[:200]}")
            return []
        return files

    def fetch_ref(self, wt: "Worktree", branch: str) -> str:
        """Зафетчить ветку (по HTTPS+PAT, как ensure_repo) → её sha или ''."""
        remote = git_authurl(self.gitlab, wt.project) or "origin"
        args = ["fetch", "-q", remote, branch]
        # clone-on-demand — depth 1: без общей истории rebase сравнивает деревья целиком и
        # «конфликтует» во всех файлах, где ветки разошлись. Для rebase история нужна полная.
        if self._git(wt.path, "rev-parse", "--is-shallow-repository").stdout.strip() == "true":
            args.insert(2, "--unshallow")
        if git_net(["git", "-C", wt.path, *args], log=self.log, what=f"fetch {branch}").returncode != 0:
            return ""
        return self.rev_parse(wt.path, "FETCH_HEAD")

    def rebase_onto(self, wt: "Worktree", target_ref: str, lockfiles=LOCKFILES) -> tuple[bool, str]:
        """Локальный rebase ветки MR на target_ref (уже зафетченный sha/ref). Конфликты — ТОЛЬКО
        механически и ТОЛЬКО в lockfile'ах (conan.lock и т.п.; в .gitattributes часто merge=binary —
        git не сливает их построчно): трёхстороннее слияние текста, проверка JSON. Любой другой
        конфликт или несливающийся lockfile → rebase --abort, (False, список файлов).
        → (True, «N коммитов на <sha>») | (False, причина)."""
        git = ["git", "-c", "core.hooksPath=/dev/null", "-C", wt.path]
        r = _run([*git, "rebase", target_ref])
        for _ in range(200):  # шаги rebase: по коммиту ветки
            if r.returncode == 0:
                n = _run([*git, "rev-list", "--count", f"{target_ref}..HEAD"]).stdout.strip()
                return True, f"{n} коммит(ов) на {target_ref[:12]}"
            conflicted = _run([*git, "diff", "--name-only", "--diff-filter=U"]).stdout.split()
            if not conflicted:  # правка стала пустой после разрешения — коммит не нужен
                if "nothing to commit" in (r.stdout + r.stderr) or "empty" in (r.stdout + r.stderr):
                    r = _run([*git, "rebase", "--skip"])
                    continue
                _run([*git, "rebase", "--abort"])
                return False, f"rebase упал: {(r.stderr or r.stdout).strip()[-200:]}"
            bad = [f for f in conflicted if not _merge_lockfile(wt.path, f, lockfiles)]
            if bad:
                _run([*git, "rebase", "--abort"])
                code = [f for f in bad if not _is_lockfile(f, lockfiles)]
                locks = [f for f in bad if _is_lockfile(f, lockfiles)]
                # тест на реальном git (15.11): lockfile с правками соседних строк звался «конфликт не в lockfile»
                return False, "; ".join(
                    x
                    for x in (
                        "конфликт не в lockfile: " + ", ".join(code) if code else "",
                        "lockfile не сливается построчно (перегенерировать): " + ", ".join(locks) if locks else "",
                    )
                    if x
                )
            _run([*git, "add", *conflicted])
            r = _run([*git, "-c", "core.editor=true", "rebase", "--continue"])
        _run([*git, "rebase", "--abort"])
        return False, "rebase не сошёлся"

    def merge_start(self, wt: "Worktree", target_ref: str, lockfiles=LOCKFILES):
        """`git merge --no-commit target_ref` в ветку MR. lockfile'ы — механически (как в rebase).
        → (ok, конфликты в коде, удалённые в MR файлы, правленные в target, lockfile'ы, которые не
        слились (оставлена сторона MR — их перегенерирует lock-update), note)."""
        git = ["git", "-c", "core.hooksPath=/dev/null", "-C", wt.path]
        r = _run([*git, "merge", "--no-ff", "--no-commit", target_ref])
        conflicted = _run([*git, "diff", "--name-only", "--diff-filter=U"]).stdout.split()
        if r.returncode != 0 and not conflicted:
            _run([*git, "merge", "--abort"])
            return False, [], [], [], f"merge упал: {(r.stderr or r.stdout).strip()[-200:]}"
        code, deleted, locks = [], [], []
        for f in conflicted:
            stages = self._gitlink_stages(wt, f)
            if stages:  # конфликт ссылки на сабмодуль: обе стороны сдвинули указатель
                pick = self._resolve_gitlink(wt, f, stages)
                if not pick:
                    _run([*git, "merge", "--abort"])
                    return (
                        False,
                        [],
                        [],
                        [],
                        (
                            f"сабмодуль {f}: стороны разошлись ({stages.get('2', '')[:8]} в MR, "
                            f"{stages.get('3', '')[:8]} в target), ни одна не содержит другую"
                        ),
                    )
                continue
            if _merge_lockfile(wt.path, f, lockfiles):
                _run([*git, "add", f])
            elif _is_lockfile(f, lockfiles):
                _run([*git, "checkout", "--ours", "--", f])  # без маркеров; затем lock-update
                locks.append(f)
            elif _run([*git, "cat-file", "-e", f":2:{f}"]).returncode != 0:
                deleted.append(f)  # нет «ours» — MR файл удалил (modify/delete)
            else:
                code.append(f)
        return True, code, deleted, locks, ""

    # --- сабмодули -----------------------------------------------------------------------------
    def _gitlink_stages(self, wt: "Worktree", path: str) -> dict:
        """Конфликтующая ссылка на сабмодуль → {"1": base, "2": ours, "3": theirs}; не gitlink — {}."""
        out = {}
        for ln in self._git(wt.path, "ls-files", "-u", "--", path).stdout.splitlines():
            meta, _, _p = ln.partition("\t")
            mode, sha, stage = (meta.split() + ["", "", ""])[:3]
            if mode != "160000":
                return {}
            out[stage] = sha
        return out

    def _submodule_project(self, wt: "Worktree", path: str) -> str:
        from orchestrator.core.services.gitlab_api.files import submodule_project

        r = self._git(wt.path, "config", "-f", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$")
        name = next(
            (
                ln.split(" ", 1)[0][len("submodule.") : -len(".path")]
                for ln in r.stdout.splitlines()
                if ln.split(" ", 1)[-1] == path
            ),
            "",
        )
        url = self._git(wt.path, "config", "-f", ".gitmodules", f"submodule.{name}.url").stdout.strip() if name else ""
        return submodule_project(url, getattr(wt, "project", ""))

    def _resolve_gitlink(self, wt: "Worktree", path: str, stages: dict) -> str:
        """Обе стороны сдвинули ссылку: одна — потомок другой → берём более новую (в ней обе правки).
        Разошлись — '' (решает человек). Решение — в индекс; рабочее дерево сабмодуля — на этот коммит."""
        ours, theirs = stages.get("2", ""), stages.get("3", "")
        proj = self._submodule_project(wt, path)
        gl = self.gitlab
        if not (ours and theirs and proj):
            return ""
        if gl.is_ancestor(proj, ours, theirs):
            pick = theirs
        elif gl.is_ancestor(proj, theirs, ours):
            pick = ours
        else:
            pick = self._successor(proj, ours, theirs)
            if not pick:
                return ""
        self._git(wt.path, "update-index", "--cacheinfo", f"160000,{pick},{path}")
        self._checkout_submodule(wt, path, proj, pick)
        if self.log:
            self.log.info(
                f"{path}: конфликт ссылки сабмодуля снят — {pick[:8]} "
                f"({'из target' if pick == theirs else 'из MR'}, содержит обе стороны)"
            )
        return pick

    def _successor(self, proj: str, ours: str, theirs: str) -> str:
        """Стороны разошлись, потому что ветку правки сабмодуля перестроили после слияния target (adcu!2841:
        f82ba264 из atom_addon!334 осиротел после мержа !328 в master аддона). Наследник — голова ветки с тем же
        тикетом, что в коммите стороны MR, если она содержит сторону target. → sha или ''."""
        import re
        from urllib.parse import quote

        gl = self.gitlab
        try:
            enc = gl._enc(proj)
            title = (gl.cli.json("GET", f"/api/v4/projects/{enc}/repository/commits/{ours}") or {}).get("title", "")
            key = re.search(r"[A-Z][A-Z0-9]+-\d+", title or "")
            if not key:
                return ""
            heads = (
                gl.cli.json(
                    "GET", f"/api/v4/projects/{enc}/repository/branches?search={quote(key.group(0))}" f"&per_page=20"
                )
                or []
            )
        except Exception:  # noqa: BLE001 — нет API — решает человек
            return ""
        cands = [
            b["commit"]["id"] for b in heads if b.get("commit") and gl.is_ancestor(proj, theirs, b["commit"]["id"])
        ]
        if len(cands) != 1:  # нет или неоднозначно — к человеку
            return ""
        if self.log:
            self.log.info(
                f"сабмодуль {proj}: {ours[:8]} не на ветках (ветку перестроили) — беру голову ветки "
                f"{key.group(0)} {cands[0][:8]}: в ней правка MR поверх {theirs[:8]} из target"
            )
        return cands[0]

    def _checkout_submodule(self, wt: "Worktree", path: str, project: str, sha: str, branch: str = "") -> bool:
        sub = os.path.join(wt.path, path)
        if not os.path.exists(os.path.join(sub, ".git")):
            return False
        remote = git_authurl(self.gitlab, project) or "origin"
        r = git_net(["git", "-C", sub, "fetch", "-q", remote, branch or sha], log=self.log, what=f"fetch {project}")
        if r.returncode != 0:
            return False
        return run_git(sub, "checkout", "-q", "-f", sha, timeout=600).returncode == 0

    def set_submodule(self, wt: "Worktree", path: str, project: str, branch: str, sha: str) -> bool:
        """Ссылка на сабмодуль path → sha (голова ветки branch проекта project), в индекс явно:
        stage_all ссылки на сабмодули не берёт."""
        if not self._checkout_submodule(wt, path, project, sha, branch):
            return False
        return self._git(wt.path, "add", "--", path).returncode == 0

    def conflict_markers(self, wt: "Worktree", files) -> list[str]:
        """Файлы, где остались маркеры конфликта."""
        import re

        mark = re.compile(r"^(<{7}|>{7})( |$)", re.M)
        left = []
        for f in files:
            p = os.path.join(wt.path, f)
            if os.path.isfile(p):
                with open(p, encoding="utf-8", errors="replace") as fh:
                    if mark.search(fh.read()):
                        left.append(f)
        return left

    def merge_finish(self, wt: "Worktree", message: str, remove=()) -> bool:
        """Закоммитить слияние: удалить `remove` (удалённые в MR), add -A, commit."""
        for f in remove:
            self._git(wt.path, "rm", "-q", "-f", "--", f)
        stage_all(wt.path)
        r = self._git(wt.path, "-c", "core.hooksPath=/dev/null", "commit", "-q", "--no-verify", "-m", message)
        return r.returncode == 0

    def merge_abort(self, wt: "Worktree") -> None:
        if os.path.exists(os.path.join(self.rev_parse(wt.path, "--absolute-git-dir"), "MERGE_HEAD")):
            self._git(wt.path, "merge", "--abort")

    def push_with_lease(self, wt: "Worktree", source_branch: str) -> bool:
        """Запушить worktree в ветку MR с --force-with-lease на fetched-sha (чужой пуш не затираем)."""
        remote = git_authurl(self.gitlab, wt.project) or "origin"
        args = ["git", "-C", wt.path, "push"]
        if wt.remote_sha:
            args.append(f"--force-with-lease=refs/heads/{source_branch}:{wt.remote_sha}")
        args += [remote, f"HEAD:refs/heads/{source_branch}"]
        r = git_net(args, log=self.log, what=f"push {source_branch}")
        if r.returncode != 0 and self.log:
            self.log.info(f"push упал: {(r.stderr or r.stdout)[:160]}")
        return r.returncode == 0

    def catch_up_locks(self, wt: "Worktree", source_branch: str) -> bool:
        """Push отклонён: ветку сдвинули ТОЛЬКО коммиты в lockfile'ах (CI-джоба conan-lock-update после смены пина) —
        наш коммит переносится поверх них (rebase_onto сливает lockfile'ы), lease — на новую голову. → True — можно
        пушить снова; любой другой чужой коммит или конфликт — False (чужое не трогаем).
        08.12 adcu!3047: правка по ревью собралась, а push упал — CI за это время дописал conan.lock."""
        if not wt.remote_sha:
            return False
        new = self.fetch_ref(wt, source_branch)
        if not new or new == wt.remote_sha:
            return False
        changed = self._git(wt.path, "diff", "--name-only", wt.remote_sha, new).stdout.split()
        if not changed or not all(_is_lockfile(f, LOCKFILES) for f in changed):
            return False
        ok, why = self.rebase_onto(wt, new)
        if self.log:
            done = "перенёс правку" if ok else why
            self.log.info(f"push: ветку сдвинул только lock ({', '.join(changed)}) — {done}")
        if ok:
            wt.remote_sha = new
        return ok

    def prepared_checkout(self, project: str, source_branch: str) -> "Worktree | None":
        """Базовый чекаут, поставленный ensure_repo на ветку MR и очищенный (checkout -- ., fetch,
        checkout -B branch FETCH_HEAD). opencode резолвит правки кодера в базу (наш git-worktree от
        неё шарит .git и не изолирует), поэтому кодер работает ПРЯМО здесь; commit/push из базы.
        Не одноразовый — teardown не нужен, следующий ensure_repo снова почистит."""
        base = ensure_repo(self.settings, self.gitlab, project, source_branch, self.log)
        if not base:
            return None
        name, email = git_author()
        self._git(base, "config", "user.email", email)
        self._git(base, "config", "user.name", name)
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
