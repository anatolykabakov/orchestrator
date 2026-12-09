"""Jira: тикет с комментариями, поиск JQL."""

from __future__ import annotations

from orchestrator.core.services import identity
from orchestrator.core.services.units import when as _when
from orchestrator.core.mcp.gitlab_tools import common as C
from orchestrator.core.mcp.gitlab_tools.common import _STR

JIRA_DESC_CAP, JIRA_LAST_COMMENTS, JIRA_COMMENT_CAP = 4000, 8, 1500


def _jira_search(a):
    rows = C._jira().search(a["jql"], int(a.get("limit", 20)))
    return (
        "\n".join(
            f"[{r.get('key')}]({identity.jira_url()}/browse/{r.get('key')}): " f"{r.get('summary', '')}" for r in rows
        )
        or "ничего"
    )


def _clip(text: str, cap: int, what: str) -> str:
    if not cap or len(text) <= cap:
        return text
    return text[:cap] + f"… [{what} обрезан: {cap} из {len(text)} знаков, целиком — full: true]"


def _jira_issue(a):
    """Тикет с описанием и комментами (автор, дата)."""
    full = str(a.get("full", "")).lower() in ("1", "true", "yes")
    it = C._jira().issue(a["key"])
    out = [
        f"[{it.get('key', a['key'])}]({identity.jira_url()}/browse/{a['key']}): "
        f"{it.get('summary', '')} [{it.get('status', '')}] исполнитель: {it.get('assignee', '')}",
        _clip((it.get("description") or "").strip(), 0 if full else JIRA_DESC_CAP, "описание"),
        "## Комментарии",
    ]
    comments = it["comments"]
    if not full and len(comments) > JIRA_LAST_COMMENTS:
        out.append(f"(ранних комментариев {len(comments) - JIRA_LAST_COMMENTS} не показано — full: true)")
        comments = comments[-JIRA_LAST_COMMENTS:]
    cap = 8000 if full else JIRA_COMMENT_CAP
    out += [f"- {_when(c['at'])} {c['author']}: {_clip(c['body'], cap, 'комментарий')}" for c in comments]
    return "\n".join(out if it["comments"] else out[:-1] + ["(комментариев нет)"])


TOOLS = {
    "jira_issue": (
        {"key": _STR, "full": _STR},
        ["key"],
        "Тикет Jira: статус, исполнитель, описание (до 4000 знаков) и последние 8 комментариев (по 1500); "
        "full: true — всё целиком.",
        _jira_issue,
    ),
    "jira_search": (
        {"jql": _STR, "limit": _STR},
        ["jql"],
        "Поиск задач Jira по JQL.",
        _jira_search,
    ),
}
