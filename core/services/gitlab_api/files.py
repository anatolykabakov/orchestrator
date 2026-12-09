"""Чтение репозитория без чекаута: дифф/изменённые файлы MR, файлы, дерево, grep, состояние ветки."""

from __future__ import annotations

import urllib.parse


class RepoFilesMixin:
    def changes(self, mr_id: str) -> list[dict]:
        """Изменения MR по файлам: [{old_path, new_path, diff, …}] (API /changes)."""
        proj, iid = self._parts(mr_id)
        ch = self.cli.json("GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/changes")
        return list((ch or {}).get("changes", []))

    def diff(self, mr_id: str) -> str:
        return "\n".join(f"--- {c['old_path']}\n+++ {c['new_path']}\n{c['diff']}" for c in self.changes(mr_id))

    def file(
        self,
        project: str,
        path: str,
        ref: str = "HEAD",
        start: int = 1,
        end: int = 0,
        max_chars: int = 11_000,
    ) -> str:
        """Прочитать файл репозитория по GitLab API (без чекаута), с нумерацией строк. Без end — до конца файла,
        но не больше max_chars: обрезано по целой строке, в заголовке — какие строки показаны и откуда продолжить.
        25.11 (ревью сессий bag-player-cpp!130, ADAS-55322): по 150 тыс. знаков без окна плагин резал на 12 тыс.
        посреди строки без номера, пустой ответ без причины — модель запрашивала тот же файл до 7 раз."""
        from urllib.parse import quote

        enc = quote(path, safe="")
        try:
            txt = self.cli.raw(
                "GET",
                f"/api/v4/projects/{self._enc(project)}" f"/repository/files/{enc}/raw?ref={quote(ref, safe='')}",
            )
        except Exception as e:  # noqa: BLE001 — модели — причина, а не пустая строка
            code = getattr(e, "code", "") or ""
            if str(code) == "404" or "404" in str(e):
                return (
                    f"{project}:{path}@{ref}: файла нет на этом ref (404) — проверь путь gitlab_tree / ref gitlab_grep"
                )
            return f"{project}:{path}@{ref}: ошибка чтения ({type(e).__name__}: {str(e)[:160]}) — повтори тот же вызов"
        lines = txt.splitlines()
        total = len(lines)
        if not total:
            return f"{project}:{path}@{ref}: файл пуст"
        end = min(end or total, total)
        start = max(1, start)
        if start > total:
            return f"{project}:{path}@{ref}: в файле {total} строк — start={start} за концом"
        out, size, last = [], 0, start - 1
        for i, ln in enumerate(lines[start - 1 : end]):
            row = f"{start + i}: {ln}"
            if size + len(row) + 1 > max_chars and out:
                break
            out.append(row)
            size += len(row) + 1
            last = start + i
        head = f"{project}:{path}@{ref}: строки {start}–{last} из {total}"
        if last < end:
            head += f" (окно {max_chars} знаков; дальше — start={last + 1}; уже показанное не запрашивай снова)"
        return head + "\n" + "\n".join(out)

    def tree(self, project: str, path: str = "", ref: str = "HEAD", limit: int = 2000) -> list[str]:
        """Файлы репо на ref (рекурсивно, опц. под каталогом path) — навигация по чужой репе."""
        from urllib.parse import quote

        out, page = [], 1
        while len(out) < limit:
            rows = (
                self.cli.json(
                    "GET",
                    f"/api/v4/projects/{self._enc(project)}/repository/tree?recursive=true&per_page=100"
                    f"&page={page}&ref={quote(ref, safe='')}" + (f"&path={quote(path, safe='')}" if path else ""),
                )
                or []
            )
            out += [r["path"] for r in rows if r.get("type") == "blob"]
            if len(rows) < 100:
                break
            page += 1
        return out[:limit]

    def default_branch(self, project: str) -> str:
        p = self.cli.json("GET", f"/api/v4/projects/{self._enc(project)}")
        return (p or {}).get("default_branch", "master")

    def group_projects(self, group: str, limit: int = 300, search: str = "") -> list[str]:
        """Проекты группы с подгруппами (без архивных) — какие репы есть у функций, чьи они. search — поиск GitLab
        по имени/пути (на сервере: без него в большой группе нужный проект мог не попасть в первые limit)."""
        out, page = [], 1
        q = f"&search={urllib.parse.quote(search)}" if search else ""
        while len(out) < limit:
            rows = (
                self.cli.json(
                    "GET",
                    f"/api/v4/groups/{self._enc(group)}/projects?include_subgroups=true&archived=false"
                    f"&simple=true&per_page=100&page={page}{q}",
                )
                or []
            )
            out += [r["path_with_namespace"] for r in rows]
            if len(rows) < 100:
                break
            page += 1
        return sorted(out)[:limit]

    def group_grep(
        self, group: str, query: str, limit: int = 300, budget_s: float = 0, stats: dict | None = None
    ) -> list[tuple[str, str, int, str]]:
        """Поиск по коду всех реп группы (дефолтные ветки). Групповой blob-search на e-kama не включён (400) —
        по проекту, параллельно. budget_s > 0 — не дольше: 21.11 три поиска по всей adas (~890 реп) съели 38 мин
        хода триажа, и он упал по таймауту. stats ← {"scanned", "total"}. → [(project, path, line, snippet)]."""
        import concurrent.futures as cf
        import time

        projs = self.group_projects(group)
        t0, out, scanned = time.monotonic(), [], 0
        pool = cf.ThreadPoolExecutor(max_workers=6)
        try:
            futs = {pool.submit(self.grep, p, query, None, min(100, limit)): p for p in projs}
            for f in cf.as_completed(futs, timeout=budget_s or None):
                scanned += 1
                try:
                    out += [(futs[f], p, ln, t) for p, ln, t in f.result()]
                except Exception:  # noqa: BLE001 — репа без доступа/индекса — пропуск
                    pass
                if len(out) >= limit:
                    break
        except cf.TimeoutError:
            pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        if stats is not None:
            stats.update(scanned=scanned, total=len(projs), seconds=round(time.monotonic() - t0))
        return out[:limit]

    def grep(self, project: str, query: str, ref: str | None = None, limit: int = 100) -> list[tuple[str, int, str]]:
        """Серверный grep по коду репо (GitLab blob-search), без чекаута.

        Поиск по КЛЮЧЕВЫМ словам (не regex). ref honored (на e-kama advanced search включён —
        проверено: контент с ветки MR находится, с master нет). Возвращает [(path, line, snippet)].
        """
        from urllib.parse import quote

        rows, page = [], 1
        while len(rows) < limit:
            q = (
                f"/api/v4/projects/{self._enc(project)}/search"
                f"?scope=blobs&search={quote(query)}&per_page=100&page={page}"
            )
            if ref:
                q += f"&ref={quote(ref)}"
            chunk = self.cli.json("GET", q) or []
            rows += chunk
            if len(chunk) < 100:
                break
            page += 1
        out = []
        for r in rows[:limit]:
            snippet = " ".join((r.get("data") or "").split())
            out.append((r.get("path", ""), int(r.get("startline") or 0), snippet))
        return out

    def changed_files(self, mr_id: str) -> list[str]:
        proj, iid = self._parts(mr_id)
        ch = self.cli.json("GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/changes")
        return [c["new_path"] for c in (ch or {}).get("changes", []) if not c.get("deleted_file")]

    def raw_file(self, project: str, path: str, ref: str) -> str:
        """Файл репозитория по ref как есть (без нумерации); нет файла — ''."""
        from urllib.parse import quote

        try:
            return (
                self.cli.raw(
                    "GET",
                    f"/api/v4/projects/{self._enc(project)}/repository/files/{quote(path, safe='')}/raw"
                    f"?ref={quote(ref, safe='')}",
                )
                or ""
            )
        except Exception:  # noqa: BLE001 — 404: файла нет в этой репе/ветке
            return ""

    def is_behind(self, mr_id: str) -> bool:
        proj, iid = self._parts(mr_id)
        mr = self.cli.json(
            "GET",
            f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}" "?include_diverged_commits_count=true",
        )
        return bool(mr.get("diverged_commits_count"))

    def is_empty(self, mr_id: str) -> bool:
        """В MR нет изменений: последняя версия диффа — head == base (ветка совпала с target)."""
        proj, iid = self._parts(mr_id)
        vs = self.cli.json("GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/versions?per_page=1") or []
        return bool(vs) and vs[0].get("head_commit_sha") == vs[0].get("base_commit_sha")

    # --- сабмодули (bump_deps / слияние) ------------------------------------------------------
    def submodules(self, project: str, ref: str) -> list[dict]:
        """Сабмодули репы на ref: [{path, project, sha, branch}] — путь, проект в GitLab (из url .gitmodules),
        коммит, на который указывает ссылка (gitlink), ветка из `branch = …` в .gitmodules ('' — не задана)."""
        import re as _re

        text = self.raw_file(project, ".gitmodules", ref) or ""
        out = []
        for m in _re.finditer(r"\[submodule[^\]]*\]((?:\n[ \t]+[^\n]*)+)", text):
            body = m.group(1)
            path = (_re.search(r"path\s*=\s*(\S+)", body) or [None, ""])[1]
            url = (_re.search(r"url\s*=\s*(\S+)", body) or [None, ""])[1]
            branch = (_re.search(r"branch\s*=\s*(\S+)", body) or [None, ""])[1]
            sub = submodule_project(url, project)
            if not (path and sub):
                continue
            info = (
                self.cli.json(
                    "GET",
                    f"/api/v4/projects/{self._enc(project)}/repository/files/"
                    f"{self._enc(path)}?ref={self._enc(ref)}",
                )
                or {}
            )
            if info.get("blob_id"):
                out.append({"path": path, "project": sub, "sha": info["blob_id"], "branch": branch})
        return out

    def branch_sha(self, project: str, branch: str) -> str:
        """Вершина ветки в репе project ('' — ветки нет)."""
        from urllib.parse import quote

        if not branch:
            return ""
        try:
            b = (
                self.cli.json(
                    "GET", f"/api/v4/projects/{self._enc(project)}/repository/branches/{quote(branch, safe='')}"
                )
                or {}
            )
        except Exception:  # noqa: BLE001 — 404: ветки с таким именем нет
            return ""
        return (b.get("commit") or {}).get("id") or ""

    def is_ancestor(self, project: str, a: str, b: str) -> bool:
        """a — предок b (или тот же коммит) в репе project."""
        if a == b:
            return True
        r = (
            self.cli.json("GET", f"/api/v4/projects/{self._enc(project)}/repository/merge_base?refs[]={a}&refs[]={b}")
            or {}
        )
        return (r.get("id") or "") == a

    def mr_commits(self, mr_id: str) -> list[str]:
        """sha коммитов MR (до 100)."""
        proj, iid = self._parts(mr_id)
        rows = self.cli.json("GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/commits?per_page=100")
        return [c["id"] for c in rows or []]

    def project_mrs(self, project: str, state: str = "opened") -> list[dict]:
        """MR проекта: [{iid, ref, sha, branch, target, author, merged_sha}]."""
        rows = (
            self.cli.json("GET", f"/api/v4/projects/{self._enc(project)}/merge_requests?state={state}&per_page=50")
            or []
        )
        return [
            {
                "iid": m["iid"],
                "ref": f"{project}!{m['iid']}",
                "sha": m.get("sha") or "",
                "branch": m.get("source_branch", ""),
                "target": m.get("target_branch", ""),
                "author": (m.get("author") or {}).get("username", ""),
                "merged_sha": m.get("merge_commit_sha") or m.get("squash_commit_sha") or "",
            }
            for m in rows
        ]


def submodule_project(url: str, parent: str = "") -> str:
    """url сабмодуля → путь проекта в GitLab: `git@host:g/p.git`, `https://host/g/p.git`,
    относительный `../p.git` (от проекта-родителя)."""
    import posixpath
    import re as _re

    url = (url or "").strip()
    if url.startswith(("../", "./")) and parent:
        return posixpath.normpath(posixpath.join(parent, url)).removesuffix(".git")
    m = _re.match(r"^(?:[\w.+-]+@[^:/]+:|[a-z+]+://[^/]+/)(.+?)(?:\.git)?/?$", url)
    return m.group(1) if m else ""
