"""Read-only инструменты анализа + песочница (курс Модуль 2 и 6; план §6).

Инструменты подпёрты рабочим чекаутом в ws (здесь — FakeWorkspace) и/или GitLab API.
Все read_only=True: ревьюер может ЧИТАТЬ (файл, grep, callers), но не писать —
запись (post_comment) живёт вне цикла под acting-гейтом. Путь — в песочнице проекта.
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from typing import Callable


class PathEscape(Exception):
    """Попытка выйти за песочницу проекта (course Module 6: граница — код)."""


class FakeWorkspace:
    """In-memory чекаут: {project: {path: content}}. В проде — чтение с диска/GitLab."""

    def __init__(self, trees: dict[str, dict[str, str]]):
        self.trees = trees

    @staticmethod
    def _guard(path: str) -> str:
        if path.startswith("/") or ".." in path.split("/"):
            raise PathEscape(f"путь вне песочницы: {path!r}")
        return path

    def read_file(self, project: str, path: str, start: int = 1, end: int = 0) -> str:
        self._guard(path)
        content = self.trees.get(project, {}).get(path)
        if content is None:
            avail = sorted(self.trees.get(project, {}))
            return f"ERROR: нет файла {path}; есть: {avail}"
        lines = content.splitlines()
        end = end or len(lines)
        shown = lines[max(0, start - 1):end]
        return "\n".join(f"{start + i}: {ln}" for i, ln in enumerate(shown))

    def grep(self, project: str, pattern: str) -> list[tuple[str, int, str]]:
        out = []
        rx = re.compile(pattern)
        for path, content in sorted(self.trees.get(project, {}).items()):
            for i, ln in enumerate(content.splitlines(), start=1):
                if rx.search(ln):
                    out.append((path, i, ln.strip()))
        return out


@dataclass
class Tool:
    name: str
    params: list[tuple[str, bool]]      # (имя, обязателен?)
    handler: Callable[[dict], str]
    read_only: bool = True
    desc: str = ""

    def validate(self, args: dict) -> str | None:
        missing = [p for p, req in self.params if req and p not in args]
        if missing:
            return f"ERROR: нет обязательных аргументов: {missing}"
        return None

    def schema(self) -> dict:
        """OpenAI-схема функции (для нативного function-calling)."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.desc or self.name,
                "parameters": {
                    "type": "object",
                    "properties": {p: {"type": "string"} for p, _ in self.params},
                    "required": [p for p, req in self.params if req],
                },
            },
        }


def build_analysis_tools(ws: FakeWorkspace, project: str) -> dict[str, Tool]:
    """Read-only набор анализа (ревью и judge-пасс), замкнутый на проект."""

    def _read(a):
        return ws.read_file(project, a["path"], int(a.get("start", 1)), int(a.get("end", 0)))

    def _grep(a):
        hits = ws.grep(project, a["pattern"])
        if not hits:
            return f"нет совпадений {a['pattern']!r} — попробуй другой паттерн"
        return "\n".join(f"{p}:{n}: {t}" for p, n, t in hits[:50])

    def _callers(a):
        # callers ≈ grep вызовов символа минус строка ОПРЕДЕЛЕНИЯ этого символа
        sym = a["symbol"]
        hits = ws.grep(project, re.escape(sym) + r"\s*\(")
        defn = re.compile(r"\b(?:void|bool|int|auto|float|double|char|size_t|[A-Z]\w*)"
                          r"\s+(?:\w+::)?" + re.escape(sym) + r"\s*\(")
        hits = [(p, n, t) for p, n, t in hits if not defn.search(t)]
        if not hits:
            return f"вызовов {sym} не найдено"
        return "\n".join(f"{p}:{n}: {t}" for p, n, t in hits)

    return {
        "read_file": Tool("read_file", [("path", True), ("start", False), ("end", False)], _read,
                          desc="Прочитать файл репозитория (опц. диапазон строк start..end)."),
        "grep": Tool("grep", [("pattern", True)], _grep,
                     desc="Искать regex-паттерн по коду репозитория, вернуть path:line."),
        "callers": Tool("callers", [("symbol", True)], _callers,
                        desc="Найти места вызова символа (функции) в репозитории."),
    }


def build_chat_tools(root: str = "~", timeout: int = 120) -> dict[str, Tool]:
    """Инструменты чат-ассистента на сервере: bash/read_file/write_file (НЕ read-only).

    Не песочим путь (bash всё равно всемогущ) — но рабочая папка и относительные
    пути якорятся на root (дом по умолчанию). Это ассистент владельца сервера.
    """
    base = os.path.realpath(os.path.expanduser(root or "~"))

    def _resolve(path: str) -> str:
        p = os.path.expanduser(path)
        return p if os.path.isabs(p) else os.path.join(base, p)

    def _bash(a):
        r = subprocess.run(["bash", "-lc", a["cmd"]], cwd=base,
                           capture_output=True, text=True, timeout=timeout)
        out = r.stdout + (("\n[stderr]\n" + r.stderr) if r.stderr.strip() else "")
        return (out.strip() or f"(код {r.returncode}, пустой вывод)")[:4000]

    def _read(a):
        full = _resolve(a["path"])
        if not os.path.isfile(full):
            return f"ERROR: нет файла {a['path']}"
        with open(full, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        start = int(a.get("start", 1))
        end = int(a.get("end", 0)) or len(lines)
        shown = lines[max(0, start - 1):end]
        return "\n".join(f"{start + i}: {ln}" for i, ln in enumerate(shown))[:4000]

    def _write(a):
        full = _resolve(a["path"])
        os.makedirs(os.path.dirname(full) or ".", exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(a["content"])
        return f"записано {len(a['content'])} символов → {full}"

    return {
        "bash": Tool("bash", [("cmd", True)], _bash, read_only=False,
                     desc="Выполнить shell-команду на сервере (bash -lc), вернуть вывод."),
        "read_file": Tool("read_file", [("path", True), ("start", False), ("end", False)],
                          _read, desc="Прочитать файл (путь абсолютный или от дома)."),
        "write_file": Tool("write_file", [("path", True), ("content", True)], _write,
                           read_only=False, desc="Записать/создать файл с содержимым content."),
    }


def build_api_analysis_tools(gitlab, project: str, ref: str | None = None) -> dict[str, Tool]:
    """Read-only анализ через GitLab API (read_file/grep/callers) — ревью БЕЗ чекаута.

    Те же имена инструментов, что у build_analysis_tools (промпт не меняется).
    read_file — по ref ветки MR; grep/callers — keyword blob-search по дефолтной ветке
    (regex и произвольный ref доступны только с Elasticsearch — осознанное ограничение).
    """
    def _read(a):
        return gitlab.file(project, a["path"], (a.get("ref") or ref or "HEAD"),
                           int(a.get("start", 1)), int(a.get("end", 0)))

    def _grep(a):
        hits = gitlab.grep(project, a["pattern"], ref)
        if not hits:
            return f"нет совпадений {a['pattern']!r} (blob-search keyword, не regex)"
        return "\n".join(f"{p}:{ln}: {t[:110]}" for p, ln, t in hits[:50])

    def _callers(a):
        sym = a["symbol"]
        hits = gitlab.grep(project, sym, ref)
        uses = [(p, ln, t) for p, ln, t in hits if (sym + "(") in t.replace(" ", "")]
        hits = uses or hits
        if not hits:
            return f"вызовов {sym} не найдено"
        return "\n".join(f"{p}:{ln}: {t[:110]}" for p, ln, t in hits[:50])

    return {
        "read_file": Tool("read_file",
                          [("path", True), ("start", False), ("end", False), ("ref", False)],
                          _read, desc="Прочитать файл репо по GitLab API (ref = ветка MR)."),
        "grep": Tool("grep", [("pattern", True)], _grep,
                     desc="Поиск по коду НА ВЕТКЕ MR (GitLab API). Поиск по КЛЮЧЕВЫМ словам, "
                          "НЕ regex: давай точное слово/идентификатор, без | . * [] и т.п. "
                          "Вернёт path:line."),
        "callers": Tool("callers", [("symbol", True)], _callers,
                        desc="Найти вызовы символа НА ВЕТКЕ MR (GitLab API). symbol — точное "
                             "имя функции, без regex."),
    }


def build_service_tools(gitlab=None, jira=None, jira_base="", act=None, audit=None) -> dict[str, Tool]:
    """GitLab(read) + Jira(поиск/создание) для чат-ассистента — те же сервисы, что у orc.

    Тулзы отдают готовые markdown-ссылки (MR → web_url, тикет → jira_base/browse/KEY),
    чтобы в Mattermost они были кликабельны — модель переносит их в ответ как есть.
    act(action, target)->bool гейтит запись (создание тикета): в dry вернёт False.
    audit(action, target, status, detail) — журналирование эффекта (опц.).
    """
    tools: dict[str, Tool] = {}
    jb = (jira_base or "").rstrip("/")

    def _jlink(key):
        return f"[{key}]({jb}/browse/{key})" if (jb and key) else (key or "")

    def _glink(m):
        u = m.get("web_url") or ""
        return f"[{m['id']}]({u})" if u else m["id"]

    def _mr_brief(m):
        thr = m.get("threads") or []
        open_thr = [t for t in thr if not t.get("resolved")]
        return (f"{_glink(m)}  {m.get('title','')}\n"
                f"автор={m.get('author')} ветка={m.get('branch')} draft={m.get('draft')} "
                f"конфликт={m.get('has_conflicts')}\n"
                f"нерешённых тредов: {len(open_thr)}/{len(thr)}")

    if gitlab is not None and hasattr(gitlab, "file"):
        def _mrs(a):
            which = (a.get("which") or "mine").lower()
            rows = (gitlab.review_queue() if which.startswith("rev") else gitlab.open_mrs())
            if not rows:
                return "открытых MR нет"
            out = []
            for m in rows:
                flags = []
                if m.get("draft"):
                    flags.append("draft")
                if m.get("has_conflicts"):
                    flags.append("конфликт")
                ot = [t for t in (m.get("threads") or []) if not t.get("resolved")]
                if ot:
                    flags.append(f"{len(ot)} тред.")
                tail = (" [" + ", ".join(flags) + "]") if flags else ""
                out.append(f"{_glink(m)}  {m.get('title', '')}  ({m.get('branch')}){tail}")
            return "\n".join(out)

        tools["gitlab_mrs"] = Tool(
            "gitlab_mrs", [("which", False)], _mrs,
            desc="Список открытых MR: which='mine' (мои, по умолчанию) или 'review' (где я ревьюер).")
        tools["gitlab_diff"] = Tool(
            "gitlab_diff", [("mr", True)], lambda a: gitlab.diff(gitlab.get_mr(a["mr"])["id"]),
            desc="Дифф MR по URL или 'group/proj!iid'.")
        tools["gitlab_mr"] = Tool(
            "gitlab_mr", [("mr", True)], lambda a: _mr_brief(gitlab.get_mr(a["mr"])),
            desc="Сводка MR: автор/ветка/конфликт/нерешённые треды.")
        tools["gitlab_file"] = Tool(
            "gitlab_file",
            [("project", True), ("path", True), ("ref", False), ("start", False), ("end", False)],
            lambda a: gitlab.file(a["project"], a["path"], a.get("ref", "HEAD") or "HEAD",
                                  int(a.get("start", 1)), int(a.get("end", 0))),
            desc="Прочитать файл репо по GitLab API: project='group/.../repo', path, ref.")

        def _grep(a):
            hits = gitlab.grep(a["project"], a["query"], a.get("ref") or None)
            if not hits:
                return f"ничего не найдено по {a['query']!r} (blob-search keyword, не regex)"
            return "\n".join(f"{p}:{ln}: {t[:110]}" for p, ln, t in hits)

        tools["gitlab_grep"] = Tool(
            "gitlab_grep", [("project", True), ("query", True), ("ref", False)], _grep,
            desc="Grep по коду репо через GitLab API (находит определения и вызовы), без чекаута.")

    if jira is not None and hasattr(jira, "create"):
        def _search(a):
            rows = jira.search(a["jql"], limit=int(a.get("limit", 50)))
            if not rows:
                return "ничего не найдено"
            return "\n".join(f"{_jlink(r['key'])}  [{r['status']}]  {r['summary']}" for r in rows)

        def _create(a):
            if act and not act("jira create", a.get("summary", "")[:40]):
                return "СОЗДАНИЕ ОТКЛЮЧЕНО (dry-режим) — тикет НЕ создан"
            key = jira.create(a["project"], a.get("type", "Task"),
                              a["summary"], a.get("description", ""))
            if audit:
                audit("chat.jira_create", key, "ok", a["summary"][:60])
            return f"создан тикет {_jlink(key)}"

        tools["jira_search"] = Tool("jira_search", [("jql", True), ("limit", False)], _search,
                                    desc="Поиск задач Jira по JQL (напр. assignee=currentUser()).")
        tools["jira_create"] = Tool(
            "jira_create",
            [("project", True), ("summary", True), ("type", False), ("description", False)],
            _create, read_only=False,
            desc="Создать Jira-задачу: project (ключ, напр. ADAS), summary, type=Task, description.")

    return tools
