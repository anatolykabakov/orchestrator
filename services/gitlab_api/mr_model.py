"""Модель MR: сборка словаря MR из API (треды, my_threads, resolved_log, голоса) и сигналы
для digest."""

from __future__ import annotations

import re

from ..disclosure import plain, voice
from .base import _days_since, parse_ref


def _plain(body: str) -> str:
    """Текст реплики без подписи ИИ и служебных меток — для журнала решений."""
    return re.sub(r"\s+", " ", plain(body)).strip()


# боты GitLab (Security-Bot, project_<id>_bot, ghost-аккаунты CI): их отчёты — не замечания ревью,
# в работу правок и журнал решений не идут; решает человек
_BOT = re.compile(r"(^|[-_.])bot($|[-_.\d])|^ghost$|^alert-bot$|^support-bot$", re.I)
_BOT_BODY = re.compile(r"<!--\s*(policy_violation_comment|security_bot|codequality)", re.I)


def _is_bot(note: dict) -> bool:
    a = note.get("author") or {}
    return (
        bool(a.get("bot"))
        or bool(_BOT.search(a.get("username") or ""))
        or bool(_BOT_BODY.search(note.get("body") or ""))
    )


class MrModelMixin:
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
            if first.get("system") or _is_bot(first):
                continue
            human_all = [n for n in ns if not n.get("system")]
            v_first = voice(first["author"]["username"], first.get("body") or "", me)
            if first.get("resolvable") and (v_first == "ai:review" or (v_first == "me" and not mine)):
                # мои треды ревью (ассистент ревью; в чужом MR — и мои ручные замечания) — сопровождение
                pos = first.get("position") or {}
                my_threads.append(
                    {
                        "id": d["id"],
                        "note_id": first.get("id", ""),
                        "resolved": any(n.get("resolved") for n in ns),
                        "path": pos.get("new_path") or pos.get("old_path", ""),
                        "line": pos.get("new_line") or pos.get("old_line") or 0,
                        "last_author": human_all[-1]["author"]["username"],
                        "last_voice": voice(human_all[-1]["author"]["username"], human_all[-1].get("body") or "", me),
                        "notes": [
                            {
                                "author": n["author"]["username"],
                                "body": (n.get("body") or "").strip(),
                                "voice": voice(n["author"]["username"], n.get("body") or "", me),
                            }
                            for n in human_all
                        ],
                    }
                )
            # для gitlab_comments: реплики людей, мои без подписи ИИ (кроме команд чату) и ассистента ревью;
            # треды других ассистентов (свои ответы правок, чат, задача) — мимо
            if first.get("resolvable") and any(n.get("resolved") for n in ns):
                # журнал решений MR: решённый тред одной записью (что просили → чем кончилось) —
                # чтобы правка по новому треду не откатила уже решённое (!254: persistent)
                pos0 = first.get("position") or {}
                resolved_log.append(
                    {
                        "id": d["id"],
                        "path": pos0.get("new_path") or pos0.get("old_path", ""),
                        "line": pos0.get("new_line") or pos0.get("old_line") or 0,
                        "who": first["author"]["username"],
                        "ask": _plain(first.get("body") or ""),
                        "outcome": _plain(human_all[-1].get("body") or "") if len(human_all) > 1 else "",
                        "by": human_all[-1]["author"]["username"],
                    }
                )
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
                    "individual": bool(d.get("individual_note")),  # общий коммент: нельзя thread-reply
                    "author": first["author"]["username"],
                    "last_author": (human or ns)[-1]["author"]["username"],
                    "last_voice": voice(
                        (human or ns)[-1]["author"]["username"], (human or ns)[-1].get("body") or "", me
                    ),
                    "voice": v_first,
                    # id последней человеческой ноты — состояние треда для дедупа
                    # вердиктов без ответа (fc_seen): новый ответ ревьюера меняет его
                    "last_note_id": (human or ns)[-1].get("id", ""),
                    "path": pos.get("new_path") or pos.get("old_path", ""),
                    # реплики после первой (люди и агент) — тред целиком для gitlab_comments
                    "replies": [
                        {"author": n["author"]["username"], "text": (n.get("body") or "").strip()} for n in human[1:]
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
            # 24.11 ADAS-52774: поля не было — get_mr(...).get("state", "opened") принимал смерженный navigation!418
            # за открытую базу цепочки, и задача строила ветку от удалённой ветки MR («нет чекаута» на всех шагах)
            "state": mr.get("state", ""),
            "threads": threads,
            "updated_at": mr.get("updated_at", ""),
            "notes_count": int(mr.get("user_notes_count") or 0),  # watch: новая реплика → событие mr.note
            "sha": mr.get("sha", ""),
            "has_conflicts": bool(mr.get("has_conflicts")),
            "my_threads": my_threads,
            "resolved_log": resolved_log,
            "blocking_resolved": mr.get("blocking_discussions_resolved", True) is not False,
            "pipeline": {
                "status": (mr.get("head_pipeline") or {}).get("status", ""),
                "sha": (mr.get("head_pipeline") or {}).get("sha", ""),
            },
            "merge_status": mr.get("detailed_merge_status", ""),
            "reviewers": [r.get("username") for r in (mr.get("reviewers") or [])],
        }

    def get_mr(self, mr_id: str) -> dict:
        return self._mr_dict(mr_id)

    def unresolved_threads(self, mr_id: str) -> list[dict]:
        if mr_id not in self._disc:
            self._mr_dict(mr_id)  # наполнит кеш
        return [t for t in self._mr_dict(mr_id)["threads"] if not t["resolved"]]

    def mr_state(self, project: str, iid: int) -> dict:
        """Состояние MR (без тредов): {state, sha, merge_sha, web_url}. sha — head, merge_sha — мерж-
        или squash-коммит."""
        m = self.cli.json("GET", f"/api/v4/projects/{self._enc(project)}/merge_requests/{iid}") or {}
        return {
            "state": m.get("state", ""),
            "web_url": m.get("web_url", ""),
            "sha": m.get("sha") or "",
            "merge_sha": m.get("merge_commit_sha") or m.get("squash_commit_sha") or "",
            "merged_at": m.get("merged_at") or "",
        }

    def mr_base_sha(self, mr_id: str) -> str:
        """Точка ответвления MR от target (diff_refs.base_sha) — то, с чем сравнивает дифф MR GitLab."""
        proj, iid = self._parts(mr_id)
        m = self.cli.json("GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}") or {}
        return (m.get("diff_refs") or {}).get("base_sha") or ""

    def mr_signals(self, mr: dict) -> dict:
        """Сигналы для digest-классификатора (approvals/треды/конфликт/застой/CI)."""
        mid = mr["id"]
        proj, iid = self._parts(mid)
        appr = self.cli.json("GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/approvals") or {}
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
