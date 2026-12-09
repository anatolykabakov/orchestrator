"""Боевой Jira-адаптер — через atom_services_suite (куки-SSO), как у local_coder.

Duck-typed под FakeJira (poll/transition). Jira не на PAT, а на suite-клиенте
(куки из дебаг-браузера). Поллит мои открытые тикеты по JQL.
"""

from __future__ import annotations

import os

from orchestrator.core.services import identity
import sys

JIRA_JQL = "assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC"


_VIA = ("в работе", "in progress")


def atlassian_cfg() -> dict:
    """Конфиг atom_services_suite для Jira и Confluence: при пароле в env — вход формой Seraph (без браузера), suite
    сам переполучает JSESSIONID, когда сессия протухла. Общий для JiraLive и ConfluenceLive."""
    from orchestrator.core.services.integrations.suite import ensure_on_path

    ensure_on_path()
    from atom_services_suite.config import ensure_config

    cfg = ensure_config()
    if os.environ.get("ATOM_ATLASSIAN_PASSWORD"):
        login = cfg.setdefault("login", {})
        login["enabled"] = True
        # ВАЖНО: явное присваивание (не setdefault) — в конфиге username="" (ключ есть, но пустой), а
        # build_password_source возвращает None при пустом username → suite падал в browser-refresh (нет Chromium в
        # контейнере) → 401. Через `or` пустая строка заменяется дефолтом, и password-login строится.
        login["username"] = login.get("username") or (cfg.get("user") or {}).get("jira_username") or identity.login()
    return cfg


class JiraLive:
    def __init__(self, jql: str = JIRA_JQL, limit: int = 40):
        self.jql = jql
        self.limit = limit
        self._client = None
        self.transitions: list[tuple] = []
        self.created: list[tuple] = []
        self.commented: list[tuple] = []

    def _c(self):
        if self._client is None:
            cfg = atlassian_cfg()  # до импорта suite: кладёт его src в sys.path
            from atom_services_suite.clients.factory import build_jira

            self._client = build_jira(cfg)
        return self._client

    def poll(self) -> list[dict]:
        page = self._c().search(self.jql, fields=["summary", "description", "status", "components"])
        out = []
        for it in list(page.items)[: self.limit]:
            raw = getattr(it, "raw", {}) or {}
            f = raw.get("fields", {}) or {}
            comps = f.get("components") or []
            out.append(
                {
                    "id": it.key,
                    "title": getattr(it, "summary", "") or "",
                    "status": ((f.get("status") or {}).get("name", "")),
                    "component": comps[0]["name"] if comps else "",
                    "messages": [
                        {
                            "id": "d",
                            "text": (getattr(it, "description", "") or "")[:2000],
                            "author": "",
                        }
                    ],
                }
            )
        return out

    def transition(self, key: str, to_status: str, comment: str = "", role: str = "task") -> str:
        """Перевести тикет (имя перехода или статуса) и, если дан, — комментарий тем же запросом. → статус,
        куда перевели. Перехода нет из текущего статуса — исключение со списком доступных (не глотаем)."""
        from orchestrator.core.services.disclosure import mark

        c = self._c()
        want = to_status.strip().lower()
        avail = c.get_transitions(key)
        if not any(want in (x.name.strip().lower(), x.to_status.strip().lower()) for x in avail):
            # в «Готово» не пускает из «Сделать»/бэклога — workflow требует пройти «В работе»: один промежуточный шаг
            hop = next((x for x in avail if x.to_status.strip().lower() in _VIA), None)
            if hop is not None:
                c.transition_issue(key, hop.id)
                self.transitions.append((key, hop.to_status))
        t = c.transition_issue_to(key, to_status, comment=mark(comment, role, where="jira") if comment else None)
        self.transitions.append((key, to_status))
        return getattr(t, "to_status", "") or to_status

    def search(self, jql: str, limit: int = 20, desc_max: int = 2500) -> list[dict]:
        """Поиск задач по произвольному JQL (для чат-ассистента)."""
        c = self._c()
        epic_f = getattr(c, "epic_link_field", "") or ""
        fields = [
            "summary",
            "status",
            "assignee",
            "description",
            "fixVersions",
            "issuetype",
            "updated",
            "resolutiondate",
        ]
        page = c.search(jql, fields=fields + ([epic_f] if isinstance(epic_f, str) and epic_f else []))
        out = []
        for it in list(page.items)[:limit]:
            f = (getattr(it, "raw", {}) or {}).get("fields", {}) or {}
            out.append(
                {
                    "key": it.key,
                    "summary": getattr(it, "summary", "") or "",
                    "status": ((f.get("status") or {}).get("name", "")),
                    "status_category": (((f.get("status") or {}).get("statusCategory") or {}).get("key", "")),
                    "assignee": ((f.get("assignee") or {}) or {}).get("displayName", ""),
                    "description": str(f.get("description") or "")[:desc_max],
                    "fix_versions": [v.get("name", "") for v in f.get("fixVersions") or [] if isinstance(v, dict)],
                    "type": ((f.get("issuetype") or {}).get("name", "")),
                    "epic": str(f.get(epic_f) or "") if isinstance(epic_f, str) and epic_f else "",
                    "updated": str(f.get("updated") or ""),
                    "resolved": str(f.get("resolutiondate") or ""),
                }
            )
        return out

    def add_comment(self, key: str, body: str, role: str = "task"):
        """Коммент в тикет (бэклог orc-backlog)."""
        from orchestrator.core.services.disclosure import mark

        body = mark(body, role, where="jira")
        self._c().add_comment(key, body)
        self.commented.append((key, body[:60]))

    def update_comment(self, key: str, comment_id: str, body: str, role: str = "task"):
        """Заменить текст своего комментария (итог задачи обновляется на месте, а не новым комментарием)."""
        from orchestrator.core.services.disclosure import mark

        self._c().update_comment(key, comment_id, mark(body, role, where="jira"))
        self.commented.append((key, body[:60]))

    def comments(self, key: str) -> list[str]:
        """Тела комментов тикета (для дедупа бэклога)."""
        return [getattr(c, "body", "") or "" for c in self._c().list_comments(key)]

    def comments_full(self, key: str) -> list[dict]:
        """Комменты тикета с автором и временем, хронологически (события дайджеста, MCP)."""
        from orchestrator.core.services.gitlab_api.live import iso_ts

        out = [
            {
                "id": str(getattr(c, "id", "") or ""),
                "author": getattr(c, "author", "") or "",
                # логин (для «это я» и упоминания [~login]); displayName — в author
                "login": ((getattr(c, "raw", {}) or {}).get("author") or {}).get("name", ""),
                "at": iso_ts(getattr(c, "created", "") or ""),
                "body": getattr(c, "body", "") or "",
            }
            for c in self._c().list_comments(key)
        ]
        return sorted(out, key=lambda x: x["at"])

    def issue(self, key: str) -> dict:
        """Тикет целиком: summary/status/assignee/description + комменты (MCP jira_issue)."""
        # описание целиком: для задачи это главный вход (обрезка 2500 съедала «Как оценивать»/«Результат»)
        rows = self.search(f"key = {key}", limit=1, desc_max=20000)
        row = rows[0] if rows else {"key": key}
        return {**row, "comments": self.comments_full(key)}

    def create(
        self,
        project: str,
        issue_type: str,
        summary: str,
        description: str = "",
        extra: dict | None = None,
        epic: str = "",
    ) -> str:
        """Создать задачу; вернуть ключ (ADAS-NNNNN). extra — обязательные поля проекта (Team и т.п.)."""
        c = self._c()
        extra = dict(extra or {})
        # Team — через team_id клиента: он сам шлёт поле в нужном Jira виде (строкой); сырой int/str
        # в fields Jira принимала через раз («operation must be string»)
        team = extra.pop(getattr(c, "team_field", "customfield_10111"), None)
        fields = {**({"description": description} if description else {}), **extra} or None
        kw = {"epic_key": epic} if epic else {}  # эпик — полем Epic Link клиента (задачи AW-миграции)
        iss = c.create_issue(project, issue_type or "Task", summary, fields=fields, team_id=team, **kw)
        key = getattr(iss, "key", "") or ""
        self.created.append((project, key, summary))
        return key

    def description(self, key: str) -> str:
        """Описание тикета как есть (вики-разметка Jira, без обрезки)."""
        return self._c().get_issue(key, fields=["description"]).description or ""

    def set_description(self, key: str, text: str) -> None:
        """Записать описание тикета целиком (agents/shared/ticket_desc)."""
        self._c().update_issue(key, {"description": text})

    def assign(self, key: str, login: str) -> None:
        """Назначить тикет (логин Jira)."""
        self._c().assign_issue(key, login)
