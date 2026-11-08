#!/usr/bin/env python3
"""stdio-MCP с нашими GitLab/Jira-примитивами для opencode-агентов.

opencode нативно читает/грепает только локальный чекаут. Эти тулзы дают то, чего ему не
достать: статус/трейс CI, дифф/мета MR и — главное — чтение кода ЗАВИСИМОСТИ в ПРАВИЛЬНОЙ
версии (gitlab_file/gitlab_grep по точному ref), а не dev-чекаута соседней репы.

Запуск (регистрируется в opencode): python3 orchestrator/services/mcp_gitlab.py
Протокол: JSON-RPC 2.0, newline-delimited (initialize / tools/list / tools/call).
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.expanduser("~/atom"))  # чтобы импортировать orchestrator вне cwd


def _send(msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


_GL = None
_JIRA = None


def _gl():
    global _GL
    if _GL is None:
        from orchestrator.services import GitlabLive

        _GL = GitlabLive()
    return _GL


def _jira():
    global _JIRA
    if _JIRA is None:
        from orchestrator.services import JiraLive

        _JIRA = JiraLive()
    return _JIRA


# --- тулзы: имя → (схема, обработчик) -------------------------------------
def _ci_health(a):
    ci = _gl().ci(a["mr"])
    return f"status={ci.get('status')} kind={ci.get('kind')} " f"failed_jobs={ci.get('failed', [])}"


def _ci_trace(a):
    from orchestrator.services.gitlab_live import trace_errors

    return trace_errors(_gl().trace(a["mr"]) or "") or "(трейс пуст)"


def _mr_diff(a):
    return (_gl().diff(a["mr"]) or "(дифф пуст)")[:20000]


def _gitlab_file(a):
    return _gl().file(
        a["project"], a["path"], a.get("ref", "HEAD"), int(a.get("start", 1)), int(a.get("end", 0))
    )


def _gitlab_grep(a):
    hits = _gl().grep(a["project"], a["query"], a.get("ref"))
    return "\n".join(f"{p}:{ln}: {t[:160]}" for p, ln, t in hits[:60]) or "нет совпадений"


def _gitlab_mrs(a):
    which = a.get("which", "mine")
    mrs = _gl().review_queue() if which == "review" else _gl().open_mrs()
    # кликабельные markdown-ссылки (Mattermost их рендерит): [ref](web_url)
    return (
        "\n".join(f"[{m['id']}]({m.get('web_url', '')}) {m.get('title', '')}" for m in mrs)
        or "нет MR"
    )


def _mrs_for_ticket(a):
    mrs = _gl().mrs_for_ticket(a["ticket"])
    return (
        "\n".join(
            f"[{m['id']}]({m.get('web_url', '')}) ({m.get('project')}) {m.get('title', '')}"
            for m in mrs
        )
        or "нет MR"
    )


def _jira_search(a):
    rows = _jira().search(a["jql"], int(a.get("limit", 20)))
    return (
        "\n".join(
            f"[{r.get('key')}](https://jira.e-kama.com/browse/{r.get('key')}): "
            f"{r.get('summary', '')}"
            for r in rows
        )
        or "ничего"
    )


def _when(ts: float) -> str:
    import datetime

    return datetime.datetime.fromtimestamp(ts).strftime("%d.%m %H:%M") if ts else "?"


def _mr_discussions(a):
    """Треды MR с ответами: кто, когда, что; открыт/решён; где (файл:строка)."""
    notes = _gl().mr_notes(a["mr"])
    if a.get("open_only", "") in ("1", "true", "yes"):
        notes = [n for n in notes if not n["resolved"]]
    by_thread: dict = {}
    for n in notes:
        by_thread.setdefault(n["thread"], []).append(n)
    out = []
    for tid, ns in by_thread.items():
        head = ns[0]
        where = f" {head['path']}:{head['line']}" if head["path"] else ""
        state = "решён" if head["resolved"] else "открыт"
        out.append(f"### тред {tid[:8]}{where} — {state}")
        for n in ns:
            who = "агент" if n["agent"] else n["author"]
            body = n["text"].replace("<!-- orc:fix-comments -->", "").strip()
            out.append(f"- {_when(n['at'])} {who}: {body[:1500]}")
    return "\n".join(out) or "обсуждений нет"


def _jira_issue(a):
    """Тикет с описанием и комментами (автор, дата)."""
    it = _jira().issue(a["key"])
    out = [
        f"[{it.get('key', a['key'])}](https://jira.e-kama.com/browse/{a['key']}): "
        f"{it.get('summary', '')} [{it.get('status', '')}] исполнитель: {it.get('assignee', '')}",
        (it.get("description") or "").strip(),
        "## Комментарии",
    ]
    out += [f"- {_when(c['at'])} {c['author']}: {c['body'][:1500]}" for c in it["comments"]]
    return "\n".join(out if it["comments"] else out[:-1] + ["(комментариев нет)"])


def _create_mr(a):
    return str(
        _gl().create_mr(
            a["project"], a["source"], a["target"], a.get("title", ""), a.get("description", "")
        )
    )


_STR = {"type": "string"}
TOOLS = {
    "ci_health": (
        {"mr": _STR},
        ["mr"],
        "Статус CI для MR (group/proj!iid): status/kind/failed_jobs.",
        _ci_health,
    ),
    "ci_trace": ({"mr": _STR}, ["mr"], "Лог упавшего job MR (отфильтрованные ошибки).", _ci_trace),
    "mr_diff": (
        {"mr": _STR},
        ["mr"],
        "Дифф MR — что ИМЕННО изменил этот MR (вкл. бампы пинов).",
        _mr_diff,
    ),
    "gitlab_file": (
        {"project": _STR, "path": _STR, "ref": _STR, "start": _STR, "end": _STR},
        ["project", "path"],
        "Прочитать файл репо-ЗАВИСИМОСТИ в ТОЧНОЙ версии (ref).",
        _gitlab_file,
    ),
    "gitlab_grep": (
        {"project": _STR, "query": _STR, "ref": _STR},
        ["project", "query"],
        "Грепнуть код репо-зависимости на точном ref (keyword). Для кросс-репо в правильной версии.",
        _gitlab_grep,
    ),
    "gitlab_mrs": ({"which": _STR}, [], "Мои открытые MR (which=mine|review).", _gitlab_mrs),
    "mrs_for_ticket": (
        {"ticket": _STR},
        ["ticket"],
        "MR задачи ADAS-NNNNN по всем репам.",
        _mrs_for_ticket,
    ),
    "mr_discussions": (
        {"mr": _STR, "open_only": _STR},
        ["mr"],
        "Треды обсуждения MR с ответами (кто/когда/что, файл:строка, открыт/решён). "
        "open_only=true — только открытые.",
        _mr_discussions,
    ),
    "jira_issue": (
        {"key": _STR},
        ["key"],
        "Тикет Jira целиком: статус, исполнитель, описание и комментарии (автор, дата).",
        _jira_issue,
    ),
    "jira_search": (
        {"jql": _STR, "limit": _STR},
        ["jql"],
        "Поиск задач Jira по JQL.",
        _jira_search,
    ),
    "create_mr": (
        {"project": _STR, "source": _STR, "target": _STR, "title": _STR, "description": _STR},
        ["project", "source", "target"],
        "Создать MR из запушенной ветки.",
        _create_mr,
    ),
}


def _tool_list():
    return [
        {
            "name": n,
            "description": d,
            "inputSchema": {"type": "object", "properties": props, "required": req},
        }
        for n, (props, req, d, _h) in TOOLS.items()
    ]


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        mid, method, params = req.get("id"), req.get("method"), req.get("params") or {}
        if method == "initialize":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "orc-gitlab", "version": "0.1"},
                    },
                }
            )
        elif method == "notifications/initialized":
            pass
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": mid, "result": {"tools": _tool_list()}})
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                text = TOOLS[name][3](args)
            except Exception as e:  # noqa: BLE001 — ошибка тулзы = текст агенту, не краш
                text = f"ERROR: {type(e).__name__}: {e}"
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "content": [{"type": "text", "text": str(text)[:20000]}],
                        "isError": False,
                    },
                }
            )
        elif mid is not None:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {"code": -32601, "message": "method not found"},
                }
            )


if __name__ == "__main__":
    main()
