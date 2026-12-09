"""Фейки внешних систем для офлайн-демо и тестов (duck-typed, один-в-один с проксей).

В проде заменяются реальными адаптерами через atom_services_suite (куки-SSO).
"""

from __future__ import annotations

import copy
import re


class FakeGitlab:
    """Минимальный GitLab: открытые MR с диффами, запись комментов (гейтится acting)."""

    def __init__(self, mrs: list[dict] | None = None):
        # каждый MR: {id, project, title, author, diff, mine(bool), threads:[...]}
        # deepcopy — демо-данные модульные и мутируются (resolve_thread); изоляция прогонов
        self.mrs = copy.deepcopy(mrs or _DEMO_MRS)
        self.posted: list[dict] = []  # инлайн-комменты ревьюера (review)
        self.replies: list[dict] = []  # ответы в тредах (gitlab_comments)
        self.resolved: list[tuple] = []  # (mr_id, thread_id)
        self.descriptions: dict[str, str] = {}
        self.rebased: list[str] = []  # fix_pipeline
        self.retried: list[str] = []
        self.played: list = []

    def open_mrs(self, projects: list[str] | None = None) -> list[dict]:
        if not projects:
            return list(self.mrs)
        return [m for m in self.mrs if m["project"] in projects]

    def get_mr(self, mr_id: str) -> dict | None:
        return next((m for m in self.mrs if m["id"] == mr_id), None)

    def diff(self, mr_id: str) -> str:
        m = self.get_mr(mr_id)
        return m["diff"] if m else ""

    def changed_files(self, mr_id: str) -> list[str]:
        import re

        return re.findall(r"\+\+\+ b/(.+)", self.diff(mr_id))

    def unresolved_threads(self, mr_id: str) -> list[dict]:
        m = self.get_mr(mr_id)
        return [t for t in (m or {}).get("threads", []) if not t.get("resolved")]

    def mrs_for_ticket(self, key: str, repo: str | None = None, state: str = "opened") -> list[dict]:
        out = [m for m in getattr(self, "ticket_mrs", {}).get(key, []) if not repo or m.get("project") == repo]
        return out if state == "all" else [m for m in out if m.get("state", "opened") == "opened"]

    # --- запись (гейтится ctx.acting в агентах) --------------------------
    def post_comment(self, mr_id: str, line: int, note: str, path: str = "", role: str = "review"):
        self.posted.append({"mr": mr_id, "line": line, "note": note, "path": path})

    def reply_thread(self, mr_id: str, thread_id: str, text: str, role: str = "assistant"):
        self.replies.append({"mr": mr_id, "thread": thread_id, "text": text})
        for t in (self.get_mr(mr_id) or {}).get("my_threads", []):
            if t.get("id") == thread_id:
                t.setdefault("notes", []).append({"author": "me", "body": text, "voice": f"ai:{role}"})
                t["last_author"], t["last_voice"] = "me", f"ai:{role}"
        return f"n{len(self.replies)}"  # live GitlabLive возвращает id ноты — на нём держится ack «взял → итог»

    def post_note(self, mr_id: str, text: str, role: str = "assistant"):
        getattr(self, "notes", self.__dict__.setdefault("notes", [])).append({"mr": mr_id, "text": text})

    def approvals(self, mr_id: str) -> dict:
        return dict((self.get_mr(mr_id) or {}).get("approvals", {"user_has_approved": False, "user_can_approve": True}))

    def approve(self, mr_id: str, sha: str = "") -> bool:
        m = self.get_mr(mr_id) or {}
        m.setdefault("approvals", {"user_can_approve": True})["user_has_approved"] = True
        self.__dict__.setdefault("approved", []).append(mr_id)
        return True

    def resolve_thread(self, mr_id: str, thread_id: str):
        for t in (self.get_mr(mr_id) or {}).get("my_threads", []):
            if t.get("id") == thread_id:
                t["resolved"] = True
        for t in (self.get_mr(mr_id) or {}).get("threads", []):
            if t.get("id") == thread_id:
                t["resolved"] = True
        self.resolved.append((mr_id, thread_id))

    def set_description(self, mr_id: str, body: str, role: str = "fix_comments"):
        self.descriptions[mr_id] = body

    def set_title(self, mr_id: str, title: str):
        (self.get_mr(mr_id) or {})["title"] = title
        self.titles = getattr(self, "titles", []) + [(mr_id, title)]

    # --- CI / rebase (fix_pipeline) --------------------------------------
    def ci(self, mr_id: str) -> dict:
        return (self.get_mr(mr_id) or {}).get("ci", {"status": "passed"})

    def trace(self, mr_id: str) -> str:
        return self.ci(mr_id).get("trace", "")

    def is_behind(self, mr_id: str) -> bool:
        return bool((self.get_mr(mr_id) or {}).get("behind"))

    def is_empty(self, mr_id: str) -> bool:
        return bool((self.get_mr(mr_id) or {}).get("empty"))

    def rebase(self, mr_id: str, wait: float = 180.0, poll: float = 3.0) -> str:
        m = self.get_mr(mr_id)
        if m and m.get("rebase_error"):  # серверный rebase падает (конфликт по коммитам)
            return m["rebase_error"]
        if m:
            m["behind"] = False
        self.rebased.append(mr_id)
        return ""

    def jobs(self, mr_id: str) -> list[dict]:
        return (self.get_mr(mr_id) or {}).get("jobs", [])

    def retry_job(self, mr_id: str, job_id):
        self.retried.append((mr_id, job_id))
        for j in self.jobs(mr_id):
            if j["id"] == job_id:
                j["status"] = "pending"

    def retry_pipeline(self, mr_id: str, pipeline_id=None):
        m = self.get_mr(mr_id)
        if m and "ci" in m:
            m["ci"] = {**m["ci"], "status": "passed"}  # флейк прошёл на ретрае
        self.retried.append(mr_id)

    def raw_file(self, project: str, path: str, ref: str) -> str:
        return getattr(self, "files", {}).get((project, path, ref), "")

    # сабмодули: subs {(project, ref): [{path, project, sha}]}, sub_mrs {project: [mr]},
    # ancestry {(project, a, b): bool} или callable(project, a, b)
    def submodules(self, project: str, ref: str) -> list[dict]:
        return getattr(self, "subs", {}).get((project, ref), [])

    def project_mrs(self, project: str, state: str = "opened") -> list[dict]:
        if state == "merged":
            return getattr(self, "merged_mrs", {}).get(project, [])
        return getattr(self, "sub_mrs", {}).get(project, [])

    def mr_commits(self, mr_id: str) -> list[str]:
        return getattr(self, "commits", {}).get(mr_id, [])

    def is_ancestor(self, project: str, a: str, b: str) -> bool:
        anc = getattr(self, "ancestry", {})
        return a == b or (anc(project, a, b) if callable(anc) else anc.get((project, a, b), False))

    def mr_state(self, project: str, iid: int) -> dict:
        return getattr(self, "states", {}).get(f"{project}!{iid}", {"state": "opened", "merge_sha": ""})

    def branch_sha(self, project: str, branch: str) -> str:
        return getattr(self, "branches", {}).get((project, branch), "")

    def commit_mrs(self, project: str, sha: str) -> list[dict]:
        return getattr(self, "commit_mr", {}).get((project, sha), [])

    def mr_base_sha(self, mr_id: str) -> str:
        return getattr(self, "bases", {}).get(mr_id, "")

    def tags_containing(self, project: str, sha: str) -> list[str]:
        return getattr(self, "tags", {}).get((project, sha), [])

    def has_tag(self, project: str, tag: str) -> bool:
        return tag in getattr(self, "tag_names", {}).get(project, ())

    def tag_published(self, project: str, tag: str, names) -> dict:
        return getattr(self, "tag_pubs", {}).get((project, tag), {"status": "none", "refs": [], "job_url": ""})

    def published(self, mr_id: str, names) -> list[dict]:
        if mr_id in getattr(self, "pubs", {}):  # MR не из моих (open_mrs) — публикации заданы тестом
            return list(self.pubs[mr_id])
        return list((self.get_mr(mr_id) or {}).get("published", []))

    def manual_jobs(self, mr_id: str) -> list[dict]:
        return [
            j for j in (self.get_mr(mr_id) or {}).get("manual", []) if j["id"] not in {jid for _, jid in self.played}
        ]

    def play_job(self, mr_id: str, job_id):
        self.played.append((mr_id, job_id))

    def mr_signals(self, mr: dict) -> dict:
        return {
            "id": mr["id"],
            "project": mr["project"],
            "title": mr["title"],
            "draft": mr.get("draft", False),
            "ci": self.ci(mr["id"]).get("status", "none"),
            "unresolved": len(self.unresolved_threads(mr["id"])),
            "last_by_me": False,
            "approved": 0,
            "approvals_required": 1,
            "reviewers": 0 if mr.get("mine") else 1,
            "has_conflicts": bool(mr.get("behind")),
            "updated_days": mr.get("updated_days", 1),
            "mine": mr.get("mine", False),
        }

    # --- остальной интерфейс GitlabLive (тест паритета: tests/test_fakes_parity.py) — офлайн-ответы «пусто» -------
    live = False  # сырого API (cli) нет — агенты, которым он нужен, проверяют gl.live
    targets: list = []  # как у GitlabLive: явные --mr (офлайн — нет)

    def changes(self, mr_id: str) -> list[dict]:
        """Как у GitlabLive: [{old_path, new_path, diff}] — из диффа MR, по заголовкам «--- a/ / +++ b/»."""
        out, cur = [], None
        for ln in self.diff(mr_id).splitlines():
            if ln.startswith("--- "):
                cur = {"old_path": ln[4:].removeprefix("a/"), "new_path": "", "diff": ""}
                out.append(cur)
            elif ln.startswith("+++ "):
                if cur is None:
                    cur = {"old_path": "", "new_path": "", "diff": ""}
                    out.append(cur)
                cur["new_path"] = ln[4:].removeprefix("b/")
                cur["old_path"] = cur["old_path"] or cur["new_path"]
            elif cur is not None:
                cur["diff"] += ln + "\n"
        return out

    def create_mr(self, project: str, source: str, target: str, title: str, description: str = "", role: str = "task"):
        iid = 900 + len(self.created)
        self.created.append({"project": project, "source": source, "target": target, "title": title, "iid": iid})
        return f"{project}!{iid}"

    def default_branch(self, project: str) -> str:
        return "master"

    def edit_note(self, mr_id: str, note_id: str, text: str, role: str = "chat"):
        self.edited.append((mr_id, note_id, text))

    def failed_trace(self, mr_id: str, job: str = "", why: dict | None = None) -> tuple[dict, str]:
        """Как у GitlabLive: (упавшая джоба {name, stage, id}, трейс). Джоба — из jobs MR со статусом failed (если
        есть), трейс — trace(mr): офлайн-ответ тот же, что раньше давал gl.trace."""
        failed = [j for j in self.jobs(mr_id) if j.get("status") == "failed"]
        if job:
            failed = [j for j in failed if str(j.get("id")) == str(job) or j.get("name") == job]
        hit = failed[0] if failed else {}
        info = {"name": hit.get("name", ""), "stage": hit.get("stage", ""), "id": hit.get("id")} if hit else {}
        raw = self.trace(mr_id)
        if why is not None and not raw:
            why["reason"] = "трейс пуст"
        return info, raw

    def file(self, project: str, path: str, ref: str = "HEAD", start: int = 1, end: int = 0, max_chars: int = 0) -> str:
        return self.raw_file(project, path, ref)

    def grep(self, project: str, query: str, ref: str | None = None, limit: int = 100) -> list[tuple]:
        return []

    def group_grep(self, group: str, query: str, limit: int = 300, budget_s: float = 0, stats: dict | None = None):
        return []

    def group_projects(self, group: str, limit: int = 300, search: str = "") -> list[str]:
        return sorted({m["project"] for m in self.mrs if m["project"].startswith(group)})

    def host(self) -> str:
        return "gitlab.fake"

    def job_artifact(self, mr_id: str, job_id, path: str) -> str:
        return ""

    def me(self) -> str:
        return "me"

    def mr_notes(self, mr_id: str) -> list[dict]:
        return []

    def mrs_of_branch(self, project: str, branch: str) -> list[dict] | None:
        return [m for m in self.mrs if m["project"] == project and m.get("branch") == branch]

    def my_id(self) -> int | None:
        return None

    def qwen_threads(self, trigger: str = "@qwen", limit: int = 10) -> list[dict]:
        return []

    def react_note(self, mr_id: str, note_id: str, emoji: str):
        self.reactions.append((mr_id, note_id, emoji))

    def unreact_note(self, mr_id: str, note_id: str, emoji: str):
        self.reactions.append((mr_id, note_id, f"-{emoji}"))

    def _discussions(self, proj: str, iid: int) -> list[dict]:
        """Как у GitlabBase: дискуссии MR (сырой формат) — офлайн из threads MR."""
        m = self.get_mr(f"{proj}!{iid}") or {}
        return [
            {"id": t.get("id"), "notes": t.get("notes") or [{"body": t.get("body", ""), "system": False}]}
            for t in m.get("threads", [])
        ]

    def review_queue(self, projects=None) -> list[dict]:
        return [m for m in self.open_mrs(projects) if not m.get("mine")]

    def token(self) -> str:
        return ""

    def tree(self, project: str, path: str = "", ref: str = "HEAD", limit: int = 2000) -> list[str]:
        return []

    def __getattr__(self, name: str):
        # списки записей заводятся при первом обращении (created, edited, reactions) — без правки __init__ у тестов,
        # которые наследуют FakeGitlab со своим __init__
        if name in ("created", "edited", "reactions"):
            setattr(self, name, [])
            return getattr(self, name)
        raise AttributeError(name)


class FakeMattermost:
    """Mattermost офлайн: опросы — пусто, отправки записываются (posted/replies/edits/reactions/deleted)."""

    def __init__(self, threads: dict[str, list[dict]] | None = None):
        self.threads = threads or {}
        self.posted: list[dict] = []
        self.replies: list[tuple] = []
        self.edits: list[tuple] = []
        self.reactions: list[tuple] = []
        self.deleted: list[str] = []
        self.search_error = ""  # как у MattermostLive: последняя ошибка поиска @qwen
        self.downloads: dict[str, str] = {}  # file_id → локальный путь (download офлайн)
        self.uploads: list[str] = []  # пути загруженных вложений
        self.attached: list[tuple] = []  # (текст, [file_id]) — ответы с вложениями
        self._n = 0

    def _id(self) -> str:
        self._n += 1
        return f"fakepost{self._n}"

    def team_id(self) -> str:
        return "team"

    def me(self):
        from types import SimpleNamespace

        return SimpleNamespace(id="me-id", username="me")

    def search(self, terms: str, limit: int = 30) -> list[dict]:
        return []

    def channel_posts(self, channel_id: str, since_s: float, pages: int = 5) -> list[dict]:
        return []

    def permalink(self, post_id: str) -> str:
        return f"https://mm.fake/pl/{post_id}"

    def thread(self, post_id: str) -> list[dict]:
        return list(self.threads.get(post_id, []))

    def files(self, post_id: str, thread: bool = True) -> list[dict]:
        """Вложения постов треда (поле files в threads); thread=False — только этого поста."""
        posts = [p for p in self.thread(post_id) if thread or p.get("post_id") == post_id]
        return [
            {**f, "post_id": p.get("post_id"), "author": p.get("author"), "at": p.get("at")}
            for p in posts
            for f in p.get("files") or []
        ]

    def download(self, file_id: str) -> str:
        """Офлайн: путь из downloads[file_id] (тест кладёт туда файл), иначе — нет такого вложения."""
        path = self.downloads.get(file_id)
        if not path:
            raise LookupError(f"вложения {file_id} нет")
        return path

    def post(self, target: str, text: str):
        pid = self._id()
        self.posted.append({"id": pid, "channel": target, "text": text})
        return pid

    def post_thread(self, target: str, text: str, root_id: str | None = None) -> str:
        pid = self._id()
        self.posted.append({"id": pid, "channel": target, "text": text, "root": root_id})
        return pid

    def delete(self, post_id: str) -> None:
        self.deleted.append(post_id)

    def update_post(self, post_id: str, text: str) -> None:
        self.edits.append((post_id, text))

    def upload(self, channel_id: str, path: str) -> str:
        self.uploads.append(path)
        return f"file{len(self.uploads)}"

    def reply(
        self, channel_id: str, text: str, root_id: str | None = None, role: str = "chat", files: list | None = None
    ):
        self.replies.append((root_id, text))
        if files:
            self.attached.append((text, [self.upload(channel_id, f) for f in files]))
        return self._id()

    def edit(self, post_id: str, text: str, role: str = "chat") -> None:
        self.edits.append((post_id, text))

    def react(self, post_id: str, emoji: str) -> None:
        self.reactions.append((post_id, emoji))

    def unreact(self, post_id: str, emoji: str) -> None:
        self.reactions.append((post_id, f"-{emoji}"))

    def poll_mentions_of_me(self, limit: int = 20, max_age_s: int = 21600) -> list[dict]:
        return []

    def poll_dms_to_me(self, max_age_s: int = 21600, channels: int = 20, context: int = 12) -> list[dict]:
        return []

    def poll_mentions(self, trigger: str = "@qwen", limit: int = 20, channel_max_age_s: int = 86400) -> list[dict]:
        return []


class FakeJira:
    """Минимальная Jira: тикеты + переходы статуса."""

    def __init__(self, tickets: list[dict] | None = None):
        self.tickets = copy.deepcopy(tickets or _DEMO_TICKETS)
        self.transitions: list[tuple[str, str]] = []
        self.commented: list[tuple[str, str]] = []

    def poll(self) -> list[dict]:
        return list(self.tickets)

    def add_comment(self, key: str, body: str, role: str = "task"):
        self.commented.append((key, body))

    def update_comment(self, key: str, comment_id: str, body: str, role: str = "task"):
        self.updated = getattr(self, "updated", []) + [(key, comment_id, body)]

    def comments_full(self, key: str) -> list[dict]:
        t = next((t for t in self.tickets if t.get("id") == key or t.get("key") == key), {})
        return list(t.get("comments_full", []))

    def issue(self, key: str) -> dict:
        t = next((t for t in self.tickets if t.get("id") == key or t.get("key") == key), {})
        return {**t, "key": key, "comments": t.get("comments", [])}

    def comments(self, key: str) -> list[str]:
        return [b for k, b in self.commented if k == key]

    def description(self, key: str) -> str:
        return str(self.issue(key).get("description") or "")

    def set_description(self, key: str, text: str) -> None:
        t = next((t for t in self.tickets if t.get("id") == key or t.get("key") == key), None)
        if t is None:
            self.tickets.append(t := {"key": key})
        t["description"] = text

    def transition(self, key: str, to_status: str, comment: str = "", role: str = "task") -> str:
        self.transitions.append((key, to_status))
        if comment:
            self.commented.append((key, comment))
        return to_status

    def create(
        self,
        project: str,
        issue_type: str,
        summary: str,
        description: str = "",
        extra: dict | None = None,
        epic: str = "",
    ) -> str:
        key = f"{project}-{900 + len(self.tickets)}"
        self.tickets.append(
            {
                "id": key,
                "title": summary,
                "description": description,
                "type": issue_type,
                "extra": dict(extra or {}),
                "epic": epic,
            }
        )
        return key

    def search(self, jql: str, limit: int = 20, desc_max: int = 2500) -> list[dict]:
        """Минимум для проверок: `key = X [AND assignee = currentUser()]`."""
        m = re.search(r"key\s*=\s*([A-Z][A-Z0-9]*-\d+)", jql)
        mine = "currentUser()" in jql
        out = [
            {"key": t.get("id") or t.get("key"), "summary": t.get("title") or t.get("summary", "")}
            for t in self.tickets
            if m and (t.get("id") or t.get("key")) == m.group(1) and (not mine or t.get("mine", True))
        ]
        return out[:limit]

    def assign(self, key: str, login: str) -> None:
        self.assigned = getattr(self, "assigned", []) + [(key, login)]


_DEMO_MRS = [
    {
        "id": "appware!299",
        "project": "adas/software/appware",
        "title": "DA: fix LCA handshake dropout",
        "author": "daniil.rostilov",
        "mine": False,
        "threads": [],
        "diff": (
            "--- a/da_node.cpp\n+++ b/da_node.cpp\n"
            "@@ -41,3 +41,5 @@\n"
            "+  if (eps_lca_active == 0) {\n"
            "+    deactivateDriverAssist(/*by_user=*/true);  // BUG: eats side control\n"
            "+  }\n"
        ),
    },
    {
        "id": "lmb!151",
        "project": "adas/software/local_map_builder",
        "title": "LMB: widen lane convergence window",
        "author": "anatoly.kabakov",
        "mine": True,
        "threads": [{"id": "t1", "line": 12, "text": "please add a test", "resolved": False}],
        "diff": "--- a/lane.cpp\n+++ b/lane.cpp\n@@ -10,2 +10,4 @@\n+  width = clamp(width, 0.2, 3.5);\n",
    },
    {
        "id": "lmb!152",
        "project": "adas/software/local_map_builder",
        "title": "LMB: guard lane usability on image fail",
        "author": "anatoly.kabakov",
        "mine": True,
        "threads": [],
        "behind": True,
        "ci": {
            "status": "failed",
            "kind": "code",
            "trace": "FAILED UsableTest.ImageFail: laneUsable returned true when " "v.imageFail=1 (usable.cpp)",
        },
        "diff": "--- a/usable.cpp\n+++ b/usable.cpp\n@@ -1,3 +1,3 @@\n",
    },
    {
        "id": "lmb!153",
        "project": "adas/software/local_map_builder",
        "title": "LMB: refactor width clamp",
        "author": "anatoly.kabakov",
        "mine": True,
        "threads": [],
        "behind": False,
        "ci": {
            "status": "failed",
            "kind": "infra",
            "trace": "ERROR: runner lost connection to registry (network)",
        },
        "diff": "--- a/lane.cpp\n+++ b/lane.cpp\n@@ -1,1 +1,1 @@\n",
    },
]

_DEMO_TICKETS = [
    {
        "id": "ADAS-53075",
        "title": "LMB: lane usability status for DA",
        "status": "In Progress",
        "component": "LMB",
        "messages": [{"id": "d", "text": "DA needs a 'lanes unusable' signal", "author": "nikita"}],
    },
    {
        "id": "ADAS-52714",
        "title": "Investigate DA dropout in split",
        "status": "To Do",
        "component": "DA",
        "messages": [{"id": "d", "text": "~9s dropout, root cause unknown", "author": "daniil"}],
    },
]
