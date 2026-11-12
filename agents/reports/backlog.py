"""orc-backlog — протокол сообщений между агентами через комменты Jira-тикета.

Дисциплина ack-and-steer (из курса) на ДОЛГОЖИВУЩЕЙ шине — тикет переживает раны:
  open (gitlab-comments: запрос) → in-progress (task: ack) → done+result (task: steer-back)
  → close читает владелец треда (gitlab-comments).
Append-only, состояние пункта = ПОСЛЕДНИЙ orc-backlog по его `origin`. Идемпотентность —
по `origin` (аналог steer_id). Это не «молчаливое состояние», а явные сообщения со статусом.
"""

from __future__ import annotations

import re

MARK = "🤖 orc-backlog"
OPEN, ACK, DONE = "open", "in-progress", "done"


def _field(text: str, name: str) -> str:
    m = re.search(rf"^{name}:\s*(.*)$", text, re.MULTILINE | re.IGNORECASE)
    return m.group(1).strip() if m else ""


def _body(status: str, repo: str, origin: str, task: str, result: str = "") -> str:
    lines = [MARK, f"status: {status}", f"repo: {repo}", f"origin: {origin}", f"task: {task}"]
    if result:
        lines.append(f"result: {result}")
    return "\n".join(lines)


def parse(body: str) -> dict | None:
    if MARK not in (body or ""):
        return None
    return {
        "status": _field(body, "status").lower(),
        "repo": _field(body, "repo"),
        "origin": _field(body, "origin"),
        "task": _field(body, "task"),
        "result": _field(body, "result"),
    }


def state(jira, ticket: str) -> dict:
    """origin → последний orc-backlog пункт (append-only: последний статус выигрывает)."""
    if jira is None or not ticket:
        return {}
    out = {}
    try:
        comments = jira.comments(ticket)
    except Exception:  # noqa: BLE001
        return {}
    for body in comments:
        it = parse(body)
        if it and it["origin"]:
            out[it["origin"]] = it
    return out


def by_status(st: dict, status: str) -> list:
    return [it for it in st.values() if it["status"] == status]


def emit(jira, ticket: str, repo: str, origin: str, task: str) -> bool:
    """open-пункт, идемпотентно по origin (есть любой orc-backlog по origin → не дублируем)."""
    if jira is None or not ticket:
        return False
    if origin in state(jira, ticket):
        return False
    jira.add_comment(ticket, _body(OPEN, repo, origin, task))
    return True


def ack(jira, ticket: str, it: dict):
    jira.add_comment(ticket, _body(ACK, it["repo"], it["origin"], it["task"]))


def done(jira, ticket: str, it: dict, result: str):
    jira.add_comment(ticket, _body(DONE, it["repo"], it["origin"], it["task"], result))
