"""Чтение репозитория без чекаута: дифф/изменённые файлы MR, файлы, дерево, grep, состояние ветки."""

from __future__ import annotations


class RepoFilesMixin:
    def diff(self, mr_id: str) -> str:
        proj, iid = self._parts(mr_id)
        ch = self.cli.json(
            "GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/changes"
        )
        return "\n".join(
            f"--- {c['old_path']}\n+++ {c['new_path']}\n{c['diff']}"
            for c in (ch or {}).get("changes", [])
        )

    def file(
        self, project: str, path: str, ref: str = "HEAD", start: int = 1, end: int = 0,
        max_chars: int = 150_000,
    ) -> str:
        """Прочитать файл репозитория по GitLab API (без чекаута), с нумерацией строк. Без end —
        до конца файла; длиннее max_chars — обрезано по целой строке с подсказкой, откуда продолжить."""
        from urllib.parse import quote

        enc = quote(path, safe="")
        txt = self.cli.raw(
            "GET",
            f"/api/v4/projects/{self._enc(project)}"
            f"/repository/files/{enc}/raw?ref={quote(ref, safe='')}",
        )
        lines = txt.splitlines()
        end = end or len(lines)
        start = max(1, start)
        out, size = [], 0
        for i, ln in enumerate(lines[start - 1 : end]):
            row = f"{start + i}: {ln}"
            if size + len(row) + 1 > max_chars:
                out.append(f"... (обрезано: всего {len(lines)} строк — продолжи с start={start + i})")
                break
            out.append(row)
            size += len(row) + 1
        return "\n".join(out)

    def tree(self, project: str, path: str = "", ref: str = "HEAD", limit: int = 2000) -> list[str]:
        """Файлы репо на ref (рекурсивно, опц. под каталогом path) — навигация по чужой репе."""
        from urllib.parse import quote

        out, page = [], 1
        while len(out) < limit:
            rows = self.cli.json(
                "GET",
                f"/api/v4/projects/{self._enc(project)}/repository/tree?recursive=true&per_page=100"
                f"&page={page}&ref={quote(ref, safe='')}" + (f"&path={quote(path, safe='')}" if path else ""),
            ) or []
            out += [r["path"] for r in rows if r.get("type") == "blob"]
            if len(rows) < 100:
                break
            page += 1
        return out[:limit]

    def default_branch(self, project: str) -> str:
        p = self.cli.json("GET", f"/api/v4/projects/{self._enc(project)}")
        return (p or {}).get("default_branch", "master")

    def grep(
        self, project: str, query: str, ref: str | None = None, limit: int = 100
    ) -> list[tuple[str, int, str]]:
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
        ch = self.cli.json(
            "GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/changes"
        )
        return [c["new_path"] for c in (ch or {}).get("changes", []) if not c.get("deleted_file")]

    def raw_file(self, project: str, path: str, ref: str) -> str:
        """Файл репозитория по ref как есть (без нумерации); нет файла — ''."""
        from urllib.parse import quote

        try:
            return self.cli.raw(
                "GET",
                f"/api/v4/projects/{self._enc(project)}/repository/files/{quote(path, safe='')}/raw"
                f"?ref={quote(ref, safe='')}",
            ) or ""
        except Exception:  # noqa: BLE001 — 404: файла нет в этой репе/ветке
            return ""

    def is_behind(self, mr_id: str) -> bool:
        proj, iid = self._parts(mr_id)
        mr = self.cli.json(
            "GET",
            f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}"
            "?include_diverged_commits_count=true",
        )
        return bool(mr.get("diverged_commits_count"))

    def is_empty(self, mr_id: str) -> bool:
        """В MR нет изменений: последняя версия диффа — head == base (ветка совпала с target)."""
        proj, iid = self._parts(mr_id)
        vs = self.cli.json(
            "GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/versions?per_page=1"
        ) or []
        return bool(vs) and vs[0].get("head_commit_sha") == vs[0].get("base_commit_sha")
