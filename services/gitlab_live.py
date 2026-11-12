"""Боевой GitLab-адаптер — PAT (PRIVATE-TOKEN), по контракту FakeGitlab (план «граница MVP↔прод»).

Та же авторизация, что у local_coder: PAT из env ATOM_GITLAB_PAT или
~/.services_data_cache/tokens.json. Чтение всегда; запись — только через acting-гейт
в агенте (здесь методы просто вызывают API, решение «писать ли» принимает ctx.acting).
"""

from __future__ import annotations

import datetime
import json
import time
import os
import pathlib
import re
import urllib.error
import urllib.parse
import urllib.request
from . import identity
from .disclosure import is_ai, mark, voice

GITLAB = identity.gitlab_url()  # gitlab.host в settings


def iso_ts(iso: str) -> float:
    """ISO-таймстемп (GitLab/Jira: ...Z, +03:00, +0300) → unix-время; 0 если не разобрать."""
    if not iso:
        return 0.0
    s = iso.replace("Z", "+00:00")
    s = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", s)  # +0300 → +03:00 (Jira)
    try:
        return datetime.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return 0.0


# системные ноты GitLab, значимые для статуса (апрув, Draft/Ready, мерж/закрытие)
_SYS_KEEP = re.compile(r"approved|marked .*(draft|ready)|merged|closed|reopened", re.I)


def _days_since(iso: str) -> int:
    """Дней с момента ISO-таймстемпа GitLab (updated_at)."""
    if not iso:
        return 0
    try:
        dt = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
        now = datetime.datetime.now(datetime.timezone.utc)
        return max(0, (now - dt).days)
    except ValueError:
        return 0


def _pat() -> str | None:
    p = os.environ.get("ATOM_GITLAB_PAT")
    if p:
        return p
    tp = pathlib.Path.home() / ".services_data_cache" / "tokens.json"
    if tp.exists():
        return json.loads(tp.read_text()).get("gitlab_pat")
    return None



def _plain(body: str) -> str:
    """Текст реплики без подписи ИИ и служебных меток — для журнала решений."""
    t = re.sub(r"<!--.*?-->", "", body or "", flags=re.S)
    t = t.split("\n\n🤖")[0]
    return re.sub(r"\s+", " ", t).strip()


class _Pat:
    def __init__(self, base: str, pat: str):
        self.base, self.pat = base.rstrip("/"), pat

    def _open(self, method, path, body):
        h = {"PRIVATE-TOKEN": self.pat}
        data = None
        if body is not None:
            h["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()

    def json(self, method, path, body=None):
        raw = self._open(method, path, body)
        return json.loads(raw) if raw else None

    def raw(self, method, path):  # трейсы джоб — текст, не JSON
        return self._open(method, path, None).decode("utf-8", "replace")


_COMPILER_ERR = re.compile(r"[\w./-]+\.(?:hpp|cpp|h|c|cc|cxx):\d+:\d+: (?:fatal )?error:", re.I)


def trace_errors(text: str, limit: int = 25) -> str:
    """Строки ошибок из трейса CI, отсортированные по полезности.

    Сначала компиляторские («файл:строка:col: error:» — в них причина), затем
    прочие error:/FAILED. Хвост after_script («No files to upload», «exit code
    1») — тень падения, в самый конец; на неё диагносты лечили CI вместо кода.
    """
    comp: list[str] = []
    other: list[str] = []
    for l in text.splitlines():
        if _COMPILER_ERR.search(l):
            comp.append(l.strip()[:220])
        elif "error:" in l.lower() or "FAILED" in l:
            other.append(l.strip()[:220])
    body = comp + other
    if not body:
        body = [l.strip()[:220] for l in text.splitlines()[-40:]]
    return "\n".join(body[:limit])


def parse_ref(ref: str) -> tuple[str, int]:
    """URL MR или 'proj!iid' → (project_path, iid)."""
    m = re.search(r"https?://[^/]+/(.+?)/-/merge_requests/(\d+)", ref)
    if m:
        return m.group(1), int(m.group(2))
    m = re.match(r"(.+)!(\d+)$", ref)
    if m:
        return m.group(1), int(m.group(2))
    raise ValueError(f"не распознал ссылку MR: {ref!r}")


class GitlabLive:
    """Duck-typed под FakeGitlab. targets — список URL/ref, которые отдаёт open_mrs."""

    def __init__(self, targets: list[str] | None = None, pat: str | None = None):
        self.cli = _Pat(GITLAB, pat or _pat())
        self.targets = targets or []
        self._me = None
        self._disc: dict[str, list[dict]] = {}  # mr_id -> raw discussions
        self.replies: list[dict] = []
        self.resolved: list[tuple] = []
        self.descriptions: dict[str, str] = {}
        self.pushes: list[str] = []
        self.rebased: list[str] = []
        self.retried: list[str] = []
        self.played: list = []

    # --- helpers ---------------------------------------------------------
    def me(self) -> str:
        if self._me is None:
            self._me = self.cli.json("GET", "/api/v4/user")["username"]
        return self._me

    @staticmethod
    def _enc(proj: str) -> str:
        return urllib.parse.quote(proj, safe="")

    def _discussions(self, proj: str, iid: int) -> list[dict]:
        out, page = [], 1
        while True:
            chunk = self.cli.json(
                "GET",
                f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/discussions"
                f"?per_page=100&page={page}",
            )
            if not chunk:
                break
            out += chunk
            if len(chunk) < 100:
                break
            page += 1
        return out

    def _mr_dict(self, ref: str) -> dict:
        proj, iid = parse_ref(ref)
        mr = self.cli.json("GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}")
        mr_id = f"{proj}!{iid}"
        disc = self._discussions(proj, iid)
        self._disc[mr_id] = disc
        threads, my_threads, resolved_log = [], [], []
        me = self.me()
        mine = me in {mr["author"]["username"], *(a.get("username") for a in (mr.get("assignees") or []))}
        for d in disc:
            ns = d.get("notes") or []
            if not ns:
                continue
            first = ns[0]
            if first.get("system"):
                continue
            human_all = [n for n in ns if not n.get("system")]
            v_first = voice(first["author"]["username"], first.get("body") or "", me)
            if first.get("resolvable") and (v_first == "ai:review" or (v_first == "me" and not mine)):
                # мои треды ревью (ассистент ревью; в чужом MR — и мои ручные замечания) — сопровождение
                pos = first.get("position") or {}
                my_threads.append({
                    "id": d["id"], "resolved": any(n.get("resolved") for n in ns),
                    "path": pos.get("new_path") or pos.get("old_path", ""),
                    "line": pos.get("new_line") or pos.get("old_line") or 0,
                    "last_author": human_all[-1]["author"]["username"],
                    "last_voice": voice(human_all[-1]["author"]["username"], human_all[-1].get("body") or "", me),
                    "notes": [{"author": n["author"]["username"], "body": (n.get("body") or "").strip(),
                               "voice": voice(n["author"]["username"], n.get("body") or "", me)}
                              for n in human_all],
                })
            # для fix_comments: реплики людей, мои без подписи ИИ (кроме команд чату) и ассистента ревью;
            # треды других ассистентов (свои ответы правок, чат, задача) — мимо
            if first.get("resolvable") and any(n.get("resolved") for n in ns):
                # журнал решений MR: решённый тред одной записью (что просили → чем кончилось) —
                # чтобы правка по новому треду не откатила уже решённое (!254: persistent)
                pos0 = first.get("position") or {}
                resolved_log.append({
                    "id": d["id"], "path": pos0.get("new_path") or pos0.get("old_path", ""),
                    "line": pos0.get("new_line") or pos0.get("old_line") or 0,
                    "who": first["author"]["username"], "ask": _plain(first.get("body") or ""),
                    "outcome": _plain(human_all[-1].get("body") or "") if len(human_all) > 1 else "",
                    "by": human_all[-1]["author"]["username"],
                })
            if v_first.startswith("ai:") and v_first != "ai:review":
                continue
            if v_first == "me" and (not mine or "@qwen" in (first.get("body") or "").lower()):
                continue
            resolvable = bool(first.get("resolvable"))
            # берём и инлайн-резолвабл треды, и общие ревью-комменты (individual notes) — триаж сам
            # отсеет информационные в ignore
            resolved = resolvable and any(n.get("resolved") for n in ns)
            pos = first.get("position") or {}
            line = pos.get("new_line") or pos.get("old_line") or 0
            # last_author — по последней ЧЕЛОВЕЧЕСКОЙ ноте: системные события
            # («changed this line in version N», «resolved») не считаются репликой,
            # иначе свой push помечает тред как «ответил я» и глушит коммент ревьюера
            human = [n for n in ns if not n.get("system")]
            threads.append(
                {
                    "id": d["id"],
                    "line": line,
                    "text": first.get("body", "").strip(),
                    "resolved": resolved,
                    "resolvable": resolvable,
                    "individual": bool(
                        d.get("individual_note")
                    ),  # общий коммент: нельзя thread-reply
                    "author": first["author"]["username"],
                    "last_author": (human or ns)[-1]["author"]["username"],
                    "last_voice": voice((human or ns)[-1]["author"]["username"],
                                        (human or ns)[-1].get("body") or "", me),
                    "voice": v_first,
                    # id последней человеческой ноты — состояние треда для дедупа
                    # вердиктов без ответа (fc_seen): новый ответ ревьюера меняет его
                    "last_note_id": (human or ns)[-1].get("id", ""),
                    "path": pos.get("new_path") or pos.get("old_path", ""),
                    # реплики после первой (люди и агент) — тред целиком для fix_comments
                    "replies": [
                        {"author": n["author"]["username"], "text": (n.get("body") or "").strip()}
                        for n in human[1:]
                    ],
                }
            )
        return {
            "id": mr_id,
            "iid": iid,
            "project": proj,
            "title": mr["title"],
            "description": mr.get("description") or "",
            "author": mr["author"]["username"],
            # мой — автор или исполнитель (Assignees): MR, за который отвечаю, ведём одинаково
            "mine": mine,
            "branch": mr["source_branch"],
            "target": mr.get("target_branch", ""),
            "web_url": mr["web_url"],
            "draft": mr.get("draft", False),
            "threads": threads,
            "updated_at": mr.get("updated_at", ""),
            "sha": mr.get("sha", ""),
            "has_conflicts": bool(mr.get("has_conflicts")),
            "my_threads": my_threads,
            "resolved_log": resolved_log,
            "blocking_resolved": mr.get("blocking_discussions_resolved", True) is not False,
            "pipeline": {"status": (mr.get("head_pipeline") or {}).get("status", ""),
                         "sha": (mr.get("head_pipeline") or {}).get("sha", "")},
            "merge_status": mr.get("detailed_merge_status", ""),
            "reviewers": [r.get("username") for r in (mr.get("reviewers") or [])],
        }

    def _parts(self, mr_id: str) -> tuple[str, int]:
        proj, _, iid = mr_id.rpartition("!")
        return proj, int(iid)

    # --- контракт FakeGitlab (read) --------------------------------------
    def open_mrs(self, projects=None) -> list[dict]:
        if self.targets:
            return [self._mr_dict(t) for t in self.targets]
        """Мои открытые MR: автор я или я в Assignees (без дублей, порядок — сначала свои)."""
        me = self.me()
        seen, out = set(), []
        for who in ("author_username", "assignee_username"):
            mrs = self.cli.json("GET", f"/api/v4/merge_requests?{who}={me}&state=opened&scope=all&per_page=50")
            for m in mrs or []:
                if m["web_url"] not in seen:
                    seen.add(m["web_url"])
                    out.append(self._mr_dict(f"{m['web_url']}"))
        return out

    AGENT_MARK = "<!--qwen-agent-->"  # невидим в rendered-маркдауне; помечает реплики агента

    def qwen_threads(self, trigger: str = "@qwen", limit: int = 10) -> list[dict]:
        """Мои треды в МОИХ открытых MR, где первое сообщение моё и содержит триггер.

        Это команды агенту ('@qwen ...') в GitLab-тредах — fix_comments их не видит
        (свои треды отсекаются). Агент отвечает под тем же аккаунтом, что и пользователь,
        поэтому свои реплики он помечает AGENT_MARK и они НЕ считаются состоянием треда:
        иначе собственный ответ сдвигал бы last_note_id и агент зацикливался на команде.
        text — последняя человеческая реплика (команда или ответ на вопрос агента),
        transcript — предшествующие человеческие реплики (контекст беседы).
        """
        out = []
        for m in self.open_mrs():
            for d in self._discussions(m["project"], m["iid"]):
                ns = d.get("notes") or []
                if not ns:
                    continue
                first = ns[0]
                if first.get("system") or first["author"]["username"] != self.me():
                    continue
                if trigger.lower() not in (first.get("body") or "").lower():
                    continue
                human = [
                    n
                    for n in ns
                    if not n.get("system") and self.AGENT_MARK not in (n.get("body") or "")
                    and not is_ai(n.get("body") or "")
                ]
                if not human:
                    continue
                out.append(
                    {
                        "mr": m,
                        "id": d["id"],
                        "text": human[-1].get("body", "").strip(),
                        "last_note_id": human[-1].get("id", ""),
                        "transcript": [
                            f"[{n['author']['username']}] {(n.get('body') or '')[:800]}"
                            for n in human[:-1]
                        ],
                    }
                )
                if len(out) >= limit:
                    return out
        return out

    def review_queue(self, projects=None) -> list[dict]:
        """MR, где я назначен ревьюером (очередь авто-ревью, не мои авторские)."""
        if self.targets:
            return [self._mr_dict(t) for t in self.targets]
        me = self.me()
        mrs = self.cli.json(
            "GET",
            f"/api/v4/merge_requests?reviewer_username={me}" "&state=opened&scope=all&per_page=50",
        )
        out = [self._mr_dict(m["web_url"]) for m in (mrs or [])]
        seen = {m["web_url"] for m in out}
        # мои MR (автор/исполнитель) тоже ревьюит ассистент ревью; замечания разбирает ассистент правок
        return out + [m for m in self.open_mrs() if m["web_url"] not in seen]

    def get_mr(self, mr_id: str) -> dict:
        return self._mr_dict(mr_id)

    def mr_notes(self, mr_id: str) -> list[dict]:
        """Все заметки обсуждений MR хронологически: реплики людей и агента + значимые системные
        (апрув, Draft/Ready, мерж). Для событий дайджеста и MCP mr_discussions."""
        proj, iid = self._parts(mr_id)
        disc = self._disc.get(mr_id) or self._discussions(proj, iid)
        out = []
        for d in disc:
            ns = d.get("notes") or []
            if not ns:
                continue
            pos = ns[0].get("position") or {}
            resolved = bool(ns[0].get("resolvable")) and any(n.get("resolved") for n in ns)
            for n in ns:
                body = (n.get("body") or "").strip()
                if n.get("system") and not _SYS_KEEP.search(body):
                    continue
                out.append(
                    {
                        "thread": d["id"],
                        "author": (n.get("author") or {}).get("username", ""),
                        "at": iso_ts(n.get("created_at", "")),
                        "system": bool(n.get("system")),
                        "agent": is_ai(body),
                        "path": pos.get("new_path") or pos.get("old_path") or "",
                        "line": pos.get("new_line") or pos.get("old_line") or 0,
                        "resolved": resolved,
                        "text": body,
                    }
                )
        return sorted(out, key=lambda x: x["at"])

    def unresolved_threads(self, mr_id: str) -> list[dict]:
        if mr_id not in self._disc:
            self._mr_dict(mr_id)  # наполнит кеш
        return [t for t in self._mr_dict(mr_id)["threads"] if not t["resolved"]]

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

    def mrs_for_ticket(self, key: str, repo: str | None = None) -> list[dict]:
        """След задачи: открытые MR с ключом (ADAS-NNNNN) в заголовке/ветке, опц. в одном репо.

        Инвариант «1 задача × 1 репо = 1 MR»: воркер пишет в существующий MR, не плодит.
        """
        if not key:
            return []
        mrs = (
            self.cli.json(
                "GET", f"/api/v4/merge_requests?search={key}&scope=all&state=opened&per_page=30"
            )
            or []
        )
        out = []
        for m in mrs:
            try:
                proj, iid = parse_ref(m.get("web_url", ""))
            except ValueError:
                continue
            if key not in f"{m.get('title', '')} {m.get('source_branch', '')}":
                continue
            if repo and proj != repo:
                continue
            out.append(
                {
                    "id": f"{proj}!{iid}",
                    "project": proj,
                    "iid": iid,
                    "branch": m.get("source_branch", ""),
                    "title": m.get("title", ""),
                    "web_url": m.get("web_url", ""),
                    "draft": bool(m.get("draft")),
                }
            )
        return out

    def default_branch(self, project: str) -> str:
        p = self.cli.json("GET", f"/api/v4/projects/{self._enc(project)}")
        return (p or {}).get("default_branch", "master")

    def create_mr(
        self, project: str, source: str, target: str, title: str, description: str = "", role: str = "task"
    ) -> str:
        r = self.cli.json(
            "POST",
            f"/api/v4/projects/{self._enc(project)}/merge_requests",
            {
                "source_branch": source,
                "target_branch": target,
                "title": title,
                "description": mark(description, role),
            },
        )
        return f"{project}!{r['iid']}" if r and r.get("iid") else ""

    def host(self) -> str:
        """Хост GitLab (для clone-URL/insteadOf) — gitlab.int.e-kama.com."""
        return self.cli.base.split("://", 1)[-1].strip("/")

    def token(self) -> str:
        return self.cli.pat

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

    # --- контракт FakeGitlab (write) — зовётся агентом под acting --------
    def reply_thread(self, mr_id: str, thread_id: str, text: str, role: str = "assistant"):
        text = mark(text, role)
        proj, iid = self._parts(mr_id)
        base = f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}"
        try:  # обычный тред: добавить ноту в дискуссию
            self.cli.json("POST", f"{base}/discussions/{thread_id}/notes", body={"body": text})
        except urllib.error.HTTPError:  # individual note (не тред) → общий коммент MR
            self.cli.json("POST", f"{base}/notes", body={"body": text})
        self.replies.append({"mr": mr_id, "thread": thread_id, "text": text})

    def resolve_thread(self, mr_id: str, thread_id: str):
        proj, iid = self._parts(mr_id)
        self.cli.json(
            "PUT",
            f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/discussions/{thread_id}"
            "?resolved=true",
        )
        self.resolved.append((mr_id, thread_id))

    def post_comment(self, mr_id: str, line: int, note: str, path: str = "", role: str = "review"):
        """Комментарий ревью: на строку диффа (path:line новой версии), иначе — общим комментом MR
        со ссылкой path:line (строка вне диффа / без пути GitLab позицию не примет)."""
        note = mark(note, role)
        proj, iid = self._parts(mr_id)
        base = f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}"
        if path and line:
            refs = (self.cli.json("GET", base) or {}).get("diff_refs") or {}
            if refs.get("head_sha"):
                pos = {"position_type": "text", "base_sha": refs.get("base_sha"),
                       "start_sha": refs.get("start_sha"), "head_sha": refs["head_sha"],
                       "new_path": path, "old_path": path, "new_line": int(line)}
                try:
                    self.cli.json("POST", f"{base}/discussions", body={"body": note, "position": pos})
                    return
                except urllib.error.HTTPError:
                    pass  # строки нет в диффе — общим комментом
        where = f"`{path}:{line}` — " if path else ""
        self.cli.json("POST", f"{base}/discussions", body={"body": where + note})

    def post_note(self, mr_id: str, text: str, role: str = "assistant"):
        """Общий комментарий MR (не тред на строке)."""
        proj, iid = self._parts(mr_id)
        self.cli.json("POST", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/notes",
                      body={"body": mark(text, role)})

    def approvals(self, mr_id: str) -> dict:
        """{user_has_approved, user_can_approve} для меня; {} — не прочиталось."""
        proj, iid = self._parts(mr_id)
        a = self.cli.json("GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/approvals") or {}
        return {"user_has_approved": bool(a.get("user_has_approved")),
                "user_can_approve": a.get("user_can_approve")} if a else {}

    def approve(self, mr_id: str, sha: str = "") -> bool:
        """Апрув от моего имени; sha — только если head не сдвинулся (GitLab отклонит иначе)."""
        proj, iid = self._parts(mr_id)
        try:
            self.cli.json("POST", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/approve",
                          body={"sha": sha} if sha else {})
            return True
        except urllib.error.HTTPError:
            return False

    def set_description(self, mr_id: str, body: str, role: str = "fix_comments"):
        body = mark(body, role)
        proj, iid = self._parts(mr_id)
        self.cli.json(
            "PUT",
            f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}",
            body={"description": body},
        )
        self.descriptions[mr_id] = body

    def push(self, mr_id: str):
        # push — это git в чекауте, не API; делает coder-flow. Здесь только трек.
        self.pushes.append(mr_id)

    # --- CI / pipeline (fix_pipeline) ------------------------------------
    CACHE_TTL = 60  # с: один цикл джобы читает пайплайн MR несколько раз (отбор, ci, ручные джобы, пакеты)

    def _cached(self, key, fn):
        cache = self.__dict__.setdefault("_cache", {})
        hit = cache.get(key)
        if hit and time.time() - hit[0] < self.CACHE_TTL:
            return hit[1]
        val = fn()
        cache[key] = (time.time(), val)
        return val

    def _invalidate(self):
        """После действия, меняющего пайплайн (нажать джобу, retry, ребейз), — читать заново."""
        self.__dict__.get("_cache", {}).clear()

    def _pipeline_jobs(self, proj: str, pipeline_id) -> list[dict]:
        return self._cached(("jobs", proj, pipeline_id), lambda: self.cli.json(
            "GET", f"/api/v4/projects/{self._enc(proj)}/pipelines/{pipeline_id}/jobs?per_page=100") or [])

    def _latest_pipeline(self, mr_id: str) -> dict | None:
        return self._cached(("pl", mr_id), lambda: self._latest_pipeline_fetch(mr_id))

    def _latest_pipeline_fetch(self, mr_id: str) -> dict | None:
        """Пайплайн на ТЕКУЩЕМ head MR. После force-push новейший по дате пайплайн может
        висеть на уже удалённом коммите — поэтому фильтруем по head-sha MR, а не берём [0]."""
        proj, iid = self._parts(mr_id)
        mr = self.cli.json("GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}") or {}
        head = mr.get("sha") or (mr.get("diff_refs") or {}).get("head_sha") or ""
        pls = (
            self.cli.json(
                "GET",
                f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/pipelines?per_page=20",
            )
            or []
        )
        if head:
            for p in pls:  # новейший пайплайн именно на текущем head
                if p.get("sha") == head:
                    return p
        return pls[0] if pls else None

    def _failed_jobs(self, proj: str, pipeline_id) -> list[dict]:
        """Реально упавшие джобы пайплайна (не allow_failure). Агрегатный статус пайплайна
        бывает manual/running при manual-джобах в DAG, даже если ранний job уже упал — поэтому
        красноту определяем по джобам, а не по pl['status']."""
        jobs = self._pipeline_jobs(proj, pipeline_id)
        return [j for j in jobs if j.get("status") == "failed" and not j.get("allow_failure")]

    def ci(self, mr_id: str) -> dict:
        pl = self._latest_pipeline(mr_id)
        if not pl:
            return {"status": "none"}
        proj, _ = self._parts(mr_id)
        out = {"status": pl["status"], "pipeline_id": pl["id"], "failed": [], "kind": None}
        failed = self._failed_jobs(proj, pl["id"])
        if failed:
            out["status"] = "failed"  # есть упавший job → красный, даже если pl=manual/running
            out["failed"] = [j["name"] for j in failed]
            names = " ".join(out["failed"]).lower()
            if any(k in names for k in ("lint", "clang", "format", "style", "conan-lock")):
                out["kind"] = "lint"
            elif any(k in names for k in ("build", "compile", "test", "coverage", "static", "tidy",
                                          "analy", "cppcheck", "sanit")):
                # static_analysis (clang-tidy -warnings-as-errors) — ошибка в коде, перезапуск не поможет
                out["kind"] = "code"
            else:
                out["kind"] = "infra"
        return out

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

    def mr_state(self, project: str, iid: int) -> dict:
        """Состояние MR (без тредов): {state, sha, merge_sha, web_url}. sha — head, merge_sha — мерж-
        или squash-коммит."""
        m = self.cli.json("GET", f"/api/v4/projects/{self._enc(project)}/merge_requests/{iid}") or {}
        return {"state": m.get("state", ""), "web_url": m.get("web_url", ""), "sha": m.get("sha") or "",
                "merge_sha": m.get("merge_commit_sha") or m.get("squash_commit_sha") or ""}

    def tags_containing(self, project: str, sha: str) -> list[str]:
        """Теги репы, в истории которых есть коммит sha."""
        refs = self.cli.json(
            "GET", f"/api/v4/projects/{self._enc(project)}/repository/commits/{sha}/refs?type=tag&per_page=100"
        ) or []
        return [r["name"] for r in refs if r.get("type") == "tag"]

    def tag_published(self, project: str, tag: str, names) -> dict:
        """Публикация пакета пайплайном тега: {status: success|running|failed|none, refs, job_url}."""
        from urllib.parse import quote

        from .bump import parse_uploads

        pls = self.cli.json(
            "GET", f"/api/v4/projects/{self._enc(project)}/pipelines?ref={quote(tag, safe='')}&per_page=5"
        ) or []
        if not pls:
            return {"status": "none", "refs": [], "job_url": ""}
        jobs = self._pipeline_jobs(project, pls[0]["id"])
        pub = [j for j in jobs if j.get("name") in names]
        if not pub:
            return {"status": "none", "refs": [], "job_url": ""}
        j = pub[0]
        st = j.get("status", "")
        if st != "success":
            return {"status": "failed" if st in ("failed", "canceled") else "running", "refs": [],
                    "job_url": j.get("web_url", "")}
        trace = self.cli.raw("GET", f"/api/v4/projects/{self._enc(project)}/jobs/{j['id']}/trace") or ""
        return {"status": "success", "refs": [r for r, _ in parse_uploads(trace)], "job_url": j.get("web_url", "")}

    def published(self, mr_id: str, names) -> list[dict]:
        """Пакеты, загруженные успешными джобами публикации (names) последнего пайплайна MR:
        ссылки из лога conan upload. → [{ref, rev, job_id, job_url}]."""
        from .bump import parse_uploads

        pl = self._latest_pipeline(mr_id)
        if not pl:
            return []
        proj, _ = self._parts(mr_id)
        jobs = self._pipeline_jobs(proj, pl["id"])
        out = []
        for j in jobs:
            if j.get("name") not in names or j.get("status") != "success":
                continue
            trace = self.cli.raw("GET", f"/api/v4/projects/{self._enc(proj)}/jobs/{j['id']}/trace") or ""
            for ref, rev in parse_uploads(trace):
                out.append({"ref": ref, "rev": rev, "job_id": j["id"], "job_url": j.get("web_url", "")})
        return out

    def manual_jobs(self, mr_id: str) -> list[dict]:
        """Джобы последнего пайплайна MR, ждущие ручного запуска (status=manual: предыдущие стейджи
        прошли, кнопка активна). → [{id, name, stage}]."""
        pl = self._latest_pipeline(mr_id)
        if not pl:
            return []
        proj, _ = self._parts(mr_id)
        jobs = self._pipeline_jobs(proj, pl["id"])
        return [{"id": j["id"], "name": j["name"], "stage": j.get("stage", "")}
                for j in jobs if j.get("status") == "manual"]

    def play_job(self, mr_id: str, job_id):
        proj, _ = self._parts(mr_id)
        self.cli.json("POST", f"/api/v4/projects/{self._enc(proj)}/jobs/{job_id}/play")
        self.played.append((mr_id, job_id))
        self._invalidate()

    def retry_pipeline(self, mr_id: str, pipeline_id=None):
        proj, _ = self._parts(mr_id)
        pid = pipeline_id or (self._latest_pipeline(mr_id) or {}).get("id")
        if pid:
            self.cli.json("POST", f"/api/v4/projects/{self._enc(proj)}/pipelines/{pid}/retry")
            self.retried.append(mr_id)
            self._invalidate()
        return pid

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

    def trace(self, mr_id: str) -> str:
        pl = self._latest_pipeline(mr_id)
        if not pl:
            return ""
        proj, _ = self._parts(mr_id)
        for j in self._failed_jobs(
            proj, pl["id"]
        ):  # лог упавшего job (не завязываясь на pl.status)
            try:
                # полный трейс: компиляторская ошибка тонет в хвосте, если
                # резать («[-4000:]» = только after_script-шум). Фильтрует trace_errors.
                return self.cli.raw(
                    "GET", f"/api/v4/projects/{self._enc(proj)}/jobs/{j['id']}/trace"
                )[:4_000_000]
            except Exception:  # noqa: BLE001
                continue
        return ""

    def rebase(self, mr_id: str):
        """Серверный rebase (API, без чекаута). На конфликте GitLab вернёт ошибку."""
        proj, iid = self._parts(mr_id)
        self.cli.json("PUT", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/rebase")
        self.rebased.append(mr_id)
        self._invalidate()

    def mr_signals(self, mr: dict) -> dict:
        """Сигналы для digest-классификатора (approvals/треды/конфликт/застой/CI)."""
        mid = mr["id"]
        proj, iid = self._parts(mid)
        appr = (
            self.cli.json(
                "GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/approvals"
            )
            or {}
        )
        me = self.me()
        unresolved = 0
        last_by_me = True
        for t in mr.get("threads", []):
            if t.get("resolved") or not t.get("resolvable"):
                continue
            unresolved += 1
            if t.get("last_author") != me:
                last_by_me = False
        return {
            "id": mid,
            "project": proj,
            "title": mr.get("title", ""),
            "draft": mr.get("draft", False),
            "ci": (self.ci(mid) or {}).get("status", "none"),
            "unresolved": unresolved,
            "last_by_me": last_by_me,
            "approved": len(appr.get("approved_by") or []),
            "approvals_required": appr.get("approvals_required", 0) or 0,
            "reviewers": len(mr.get("reviewers") or []),
            "has_conflicts": bool(mr.get("has_conflicts")),
            "updated_days": _days_since(mr.get("updated_at", "")),
            "mine": mr.get("mine", False),
        }
