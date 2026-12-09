"""Запись в GitLab — зовётся агентом под acting: ответы/комментарии, резолв, апрув, описание,
создание MR, серверный rebase."""

from __future__ import annotations

import urllib.error

from orchestrator.core.services.disclosure import mark


def _note_id(r) -> str:
    """id созданной ноты из ответа API (дискуссия → её первая нота; нота → сама) — для ссылки #note_<id>."""
    if not isinstance(r, dict):
        return ""
    if r.get("notes"):
        return str(r["notes"][-1].get("id") or "")
    return str(r.get("id") or "") if "body" in r else ""


class WriteMixin:
    def create_mr(
        self, project: str, source: str, target: str, title: str, description: str = "", role: str = "task"
    ) -> str:
        uid = self.my_id()
        r = self.cli.json(
            "POST",
            f"/api/v4/projects/{self._enc(project)}/merge_requests",
            {
                "source_branch": source,
                "target_branch": target,
                "title": title,
                "description": mark(description, role),
                # мой MR — assignee я: «мои MR», ревью/доработка демона ищут по автору ИЛИ assignee, а в проектах
                # без автоназначения (adcu-smoke-test-deploy!33) MR висел без assignee
                **({"assignee_id": uid} if uid else {}),
            },
        )
        return f"{project}!{r['iid']}" if r and r.get("iid") else ""

    # --- контракт FakeGitlab (write) — зовётся агентом под acting --------
    def reply_thread(self, mr_id: str, thread_id: str, text: str, role: str = "assistant"):
        text = mark(text, role)
        proj, iid = self._parts(mr_id)
        base = f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}"
        try:  # обычный тред: добавить ноту в дискуссию
            r = self.cli.json("POST", f"{base}/discussions/{thread_id}/notes", body={"body": text})
        except urllib.error.HTTPError:  # individual note (не тред) → общий коммент MR
            r = self.cli.json("POST", f"{base}/notes", body={"body": text})
        self.replies.append({"mr": mr_id, "thread": thread_id, "text": text})
        return _note_id(r)

    def edit_note(self, mr_id: str, note_id: str, text: str, role: str = "chat"):
        """Правка своей ноты в MR (ответ «взял в работу» → итог): та же пометка ИИ, что у reply_thread; AGENT_MARK —
        в тексте вызывающего (по нему qwen_threads отличает реплики бота от команд)."""
        proj, iid = self._parts(mr_id)
        self.cli.json(
            "PUT",
            f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/notes/{note_id}",
            body={"body": mark(text, role)},
        )

    def react_note(self, mr_id: str, note_id: str, emoji: str):
        proj, iid = self._parts(mr_id)
        self.cli.json(
            "POST",
            f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/notes/{note_id}/award_emoji",
            body={"name": emoji},
        )

    def unreact_note(self, mr_id: str, note_id: str, emoji: str):
        """Снять свою реакцию: id награды — из списка (своя — по моему логину)."""
        proj, iid = self._parts(mr_id)
        base = f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/notes/{note_id}/award_emoji"
        me = self.me()
        for a in self.cli.json("GET", base) or []:
            if a.get("name") == emoji and (a.get("user") or {}).get("username") == me:
                self.cli.json("DELETE", f"{base}/{a['id']}")

    def resolve_thread(self, mr_id: str, thread_id: str):
        proj, iid = self._parts(mr_id)
        self.cli.json(
            "PUT",
            f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/discussions/{thread_id}" "?resolved=true",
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
                pos = {
                    "position_type": "text",
                    "base_sha": refs.get("base_sha"),
                    "start_sha": refs.get("start_sha"),
                    "head_sha": refs["head_sha"],
                    "new_path": path,
                    "old_path": path,
                    "new_line": int(line),
                }
                try:
                    return _note_id(self.cli.json("POST", f"{base}/discussions", body={"body": note, "position": pos}))
                except urllib.error.HTTPError:
                    pass  # строки нет в диффе — общим комментом
        where = (f"`{path}:{line}` — " if line else f"`{path}` — ") if path else ""  # без строки — без «:0»
        return _note_id(self.cli.json("POST", f"{base}/discussions", body={"body": where + note}))

    def post_note(self, mr_id: str, text: str, role: str = "assistant"):
        """Общий комментарий MR (не тред на строке)."""
        proj, iid = self._parts(mr_id)
        self.cli.json(
            "POST", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/notes", body={"body": mark(text, role)}
        )

    def approvals(self, mr_id: str) -> dict:
        """{user_has_approved, user_can_approve} для меня; {} — не прочиталось."""
        proj, iid = self._parts(mr_id)
        a = self.cli.json("GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/approvals") or {}
        return (
            {"user_has_approved": bool(a.get("user_has_approved")), "user_can_approve": a.get("user_can_approve")}
            if a
            else {}
        )

    def approve(self, mr_id: str, sha: str = "") -> bool:
        """Апрув от моего имени; sha — только если head не сдвинулся (GitLab отклонит иначе)."""
        proj, iid = self._parts(mr_id)
        try:
            self.cli.json(
                "POST",
                f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/approve",
                body={"sha": sha} if sha else {},
            )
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

    def set_title(self, mr_id: str, title: str):
        proj, iid = self._parts(mr_id)
        self.cli.json("PUT", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}", body={"title": title})
        self._invalidate()

    def rebase(self, mr_id: str, wait: float = 180.0, poll: float = 3.0) -> str:
        """Серверный rebase (API, без чекаута). Асинхронный: PUT лишь ставит его в очередь — ждём конца
        (`rebase_in_progress`) и читаем `merge_error`. → '' — ветка перебазирована; иначе причина
        (конфликт по коммитам при has_conflicts=false — навигация !254; таймаут)."""
        import time

        proj, iid = self._parts(mr_id)
        base = f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}"
        before = (self.cli.json("GET", base) or {}).get("sha", "")
        self.cli.json("PUT", f"{base}/rebase")
        self._invalidate()
        deadline = time.time() + wait
        while True:
            m = self.cli.json("GET", f"{base}?include_rebase_in_progress=true") or {}
            if not m.get("rebase_in_progress"):
                err = (m.get("merge_error") or "").strip()
                if err and "rebase" in err.lower() and m.get("sha") == before:
                    return err
                self.rebased.append(mr_id)
                return ""
            if time.time() > deadline:
                return f"серверный rebase не закончился за {int(wait)} с"
            time.sleep(poll)
