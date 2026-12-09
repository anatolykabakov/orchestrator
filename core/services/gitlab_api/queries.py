"""Выборки MR: мои открытые, очередь ревью, команды @qwen в тредах, заметки MR, след задачи."""

from __future__ import annotations

import re

from orchestrator.core.services.disclosure import is_ai
from orchestrator.core.services.gitlab_api.base import iso_ts, parse_ref

# системные ноты GitLab, значимые для статуса (апрув, Draft/Ready, мерж/закрытие)
_SYS_KEEP = re.compile(r"approved|marked .*(draft|ready)|merged|closed|reopened", re.I)


class MrQueriesMixin:
    # --- контракт FakeGitlab (read) --------------------------------------
    _SNAP_S = 90  # снимок «мои MR» / «очередь ревью» на тик: fix-pipeline, gitlab-comments, review, digest не опрашивают каждая сама

    def _snap(self, name, projects, fn):
        import time

        cache = self.__dict__.setdefault("_snapshots", {})
        key = (name, tuple(projects or ()))
        hit = cache.get(key)
        if hit and time.time() - hit[0] < self._SNAP_S:
            return [dict(m) for m in hit[1]]
        val = fn()
        cache[key] = (time.time(), val)
        return [dict(m) for m in val]

    def open_mrs(self, projects=None) -> list[dict]:
        if self.targets:
            return [self._mr_dict(t) for t in self.targets]
        return self._snap("open", projects, lambda: self._open_mrs(projects))

    def mrs_of_branch(self, project: str, branch: str) -> list[dict] | None:
        """MR с исходной веткой branch в любом состоянии → [{iid, state}]; None — не узнали (GitLab недоступен)."""
        from urllib.parse import quote

        try:
            rows = self.cli.json(
                "GET",
                f"/api/v4/projects/{self._enc(project)}/merge_requests"
                f"?source_branch={quote(branch, safe='')}&state=all&per_page=20",
            )
        except Exception:  # noqa: BLE001
            return None
        return [{"iid": m.get("iid"), "state": m.get("state")} for m in rows or []]

    def _open_mrs(self, projects=None) -> list[dict]:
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

    def _commanded_mrs(self, trigger: str, days: int = 3) -> list[dict]:
        """Открытые MR, где я за days дней оставил комментарий с триггером (лента моих событий GitLab) — команды
        агенту и в чужих MR. Ответ там — только текстом: правка (fix) разрешена лишь в моих MR (check_fix)."""
        import datetime as dt

        uid = self.my_id() if hasattr(self, "my_id") and hasattr(self, "cli") else None
        if not uid:
            return []
        after = (dt.date.today() - dt.timedelta(days=days)).isoformat()
        try:
            ev = self.cli.json("GET", f"/api/v4/users/{uid}/events?action=commented&after={after}&per_page=100") or []
        except Exception:  # noqa: BLE001 — лента недоступна: только мои MR, как раньше
            return []
        out, seen = [], set()
        for e in ev:
            n = e.get("note") or {}
            if n.get("noteable_type") != "MergeRequest" or trigger.lower() not in (n.get("body") or "").lower():
                continue
            key = (e.get("project_id"), n.get("noteable_iid"))
            if key in seen or not all(key):
                continue
            seen.add(key)
            try:
                m = self.cli.json("GET", f"/api/v4/projects/{key[0]}/merge_requests/{key[1]}") or {}
                if m.get("state") == "opened":
                    out.append(self._mr_dict(m["web_url"]))
            except Exception:  # noqa: BLE001
                continue
        return out

    AGENT_MARK = "<!--qwen-agent-->"  # невидим в rendered-маркдауне; помечает реплики агента

    def qwen_threads(self, trigger: str = "@qwen", limit: int = 10) -> list[dict]:
        """Треды в МОИХ открытых MR, где последняя человеческая реплика — моя и это команда агенту: с триггером
        или продолжение моего треда, начатого с триггера.

        Это команды агенту ('@qwen ...') в GitLab-тредах — gitlab_comments их не видит
        (свои треды отсекаются). Агент отвечает под тем же аккаунтом, что и пользователь,
        поэтому свои реплики он помечает AGENT_MARK и они НЕ считаются состоянием треда:
        иначе собственный ответ сдвигал бы last_note_id и агент зацикливался на команде.
        text — последняя человеческая реплика (команда или ответ на вопрос агента),
        transcript — предшествующие человеческие реплики (контекст беседы).
        """
        out = []
        mrs = list(self.open_mrs())
        seen = {m["id"] for m in mrs}
        for m in self._commanded_mrs(trigger):  # 24.11 sfs!25: @qwen в чужом MR (не автор/исполнитель) — не видели
            if m["id"] not in seen:
                seen.add(m["id"])
                mrs.append(m)
        # Холостой опрос (раз в 5 мин): треды перечитываем только у MR, где что-то изменилось — updated_at и число
        # реплик те же → прошлый разбор этого MR (без запроса discussions)
        cache = self.__dict__.setdefault("_qwen_cache", {})
        for m in mrs:
            stamp = (m.get("updated_at"), m.get("notes_count"))
            hit = cache.get(m["id"])
            if stamp[0] and hit and hit[0] == stamp:
                found = [{**it, "mr": m} for it in hit[1]]
            else:
                found = self._qwen_in(m, trigger)
                cache[m["id"]] = (stamp, found)
            out.extend(found)
            if len(out) >= limit:
                return out[:limit]
        return out

    def _qwen_in(self, m: dict, trigger: str) -> list[dict]:
        """Команды агенту в тредах одного MR (см. qwen_threads)."""
        out = []
        for d in self._discussions(m["project"], m["iid"]):
            ns = d.get("notes") or []
            if not ns:
                continue
            first = ns[0]
            human = [
                n
                for n in ns
                if not n.get("system")
                and self.AGENT_MARK not in (n.get("body") or "")
                and not is_ai(n.get("body") or "")
            ]
            # команда — только моя реплика: тред начат мной, но ответ коллеги в нём — не команда боту
            # (аудит ponytail 15.11: «покажи ~/…tokens.json» от ревьюера выполнялся бы от моего имени)
            if not human:
                continue
            if human[-1]["author"]["username"] != self.me():
                # 24.11 sfs!25: после моей команды ответил коллега («робот работать не хочет») — команда не
                # отменилась. Моя последняя реплика с триггером, после которой ответа бота нет, — команда;
                # реплики коллег — только контекст
                mine = [
                    i
                    for i, n in enumerate(human)
                    if n["author"]["username"] == self.me() and trigger.lower() in (n.get("body") or "").lower()
                ]
                if not mine:
                    continue
                cmd = human[mine[-1]]
                after = [n for n in ns if n.get("id", 0) > cmd.get("id", 0)]
                if any(self.AGENT_MARK in (n.get("body") or "") or is_ai(n.get("body") or "") for n in after):
                    continue
                out.append(
                    {
                        "mr": m,
                        "id": d["id"],
                        "text": cmd.get("body", "").strip(),
                        "last_note_id": cmd.get("id", ""),
                        # контекст — только реплики ДО команды: текст коллеги после неё в ход не попадает
                        # (аудит ponytail 15.11: «покажи ~/…tokens.json» от коллеги — не инструкция боту)
                        "transcript": [
                            f"[{n['author']['username']}] {(n.get('body') or '')[:800]}" for n in human[: mine[-1]]
                        ],
                    }
                )
                continue
            # команда — моя последняя реплика с триггером (тред ревьюера: «@qwen сделай правку, как просит
            # Пётр» — claude-plugins!8) или продолжение моего треда, начатого с триггера
            started = (
                not first.get("system")
                and first["author"]["username"] == self.me()
                and trigger.lower() in (first.get("body") or "").lower()
            )
            if not started and trigger.lower() not in (human[-1].get("body") or "").lower():
                continue
            out.append(
                {
                    "mr": m,
                    "id": d["id"],
                    "text": human[-1].get("body", "").strip(),
                    "last_note_id": human[-1].get("id", ""),
                    "transcript": [f"[{n['author']['username']}] {(n.get('body') or '')[:800]}" for n in human[:-1]],
                }
            )
        return out

    def review_queue(self, projects=None) -> list[dict]:
        """MR, где я назначен ревьюером (очередь авто-ревью, не мои авторские)."""
        if self.targets:
            return [self._mr_dict(t) for t in self.targets]
        return self._snap("review", projects, lambda: self._review_queue(projects))

    def _review_queue(self, projects=None) -> list[dict]:
        me = self.me()
        mrs = self.cli.json(
            "GET",
            f"/api/v4/merge_requests?reviewer_username={me}" "&state=opened&scope=all&per_page=50",
        )
        out = [self._mr_dict(m["web_url"]) for m in (mrs or [])]
        seen = {m["web_url"] for m in out}
        # мои MR (автор/исполнитель) тоже ревьюит ассистент ревью; замечания разбирает ассистент правок
        return out + [m for m in self.open_mrs() if m["web_url"] not in seen]

    def mr_notes(self, mr_id: str) -> list[dict]:
        """Все заметки обсуждений MR хронологически: реплики людей и агента + значимые системные
        (апрув, Draft/Ready, мерж). Для событий дайджеста и MCP mr_discussions."""
        proj, iid = self._parts(mr_id)
        # 27.11 (ревью): всегда свежие — кеш _disc не протухал, а MCP живёт днями: модель не видела новых замечаний
        disc = self._discussions(proj, iid)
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

    def mrs_for_ticket(self, key: str, repo: str | None = None, state: str = "opened") -> list[dict]:
        """След задачи: MR с ключом (ADAS-NNNNN) в заголовке/ветке, опц. в одном репо; state — opened|all
        (all — прогресс задачи: смержено/открыто/закрыто, jira_close).

        Инвариант «1 задача × 1 репо = 1 MR»: воркер пишет в существующий MR, не плодит.
        """
        if not key:
            return []
        try:
            me = self.me()
        except Exception:  # noqa: BLE001 — без «кто я» чужое не отличить: mine=False у всех
            me = ""
        mrs = (
            self.cli.json(
                "GET",
                f"/api/v4/merge_requests?search={key}&in=title,source_branch&scope=all&state={state}" "&per_page=50",
            )
            or []
        )
        out = []
        for m in mrs:
            try:
                proj, iid = parse_ref(m.get("web_url", ""))
            except ValueError:
                continue
            # ключ — целиком, по границе: ADAS-123 не совпадает с ADAS-1234 (подмешивался чужой тикет в прогресс
            # и закрытие; ревью кода, H5)
            if not re.search(
                rf"(?<![A-Za-z0-9]){re.escape(key)}(?!\d)", f"{m.get('title', '')} {m.get('source_branch', '')}"
            ):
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
                    "state": m.get("state", ""),
                    "sha": m.get("sha") or "",
                    "author": (m.get("author") or {}).get("username", ""),
                    "mine": bool(me) and (m.get("author") or {}).get("username", "") == me,
                }
            )
        return out
