"""Запись реального MR (MR + discussions) в обезличенную фикстуру для тестов модели MR.

python3 -m orchestrator.tests.fixtures.record_gitlab <group/proj!iid> <имя>

Обезличивание: логины → me / u1, u2…; текст реплик → «реплика N» с сохранением того, что читает код:
теги ролей `<!-- orc:... -->` и старые метки, футер ИИ, «@qwen»; проект/ветки/заголовок/описание —
заглушки. Структура (резолв, позиции, system, individual_note, порядок нот) — как в GitLab.
"""

from __future__ import annotations

import json
import os
import re
import sys

_KEEP = re.compile(r"<!--\s*orc:[^>]*-->|<!-- orc:fix-comments -->|<!--qwen-agent-->|<!--orc-review-closed-->")


def anonymize(mr: dict, disc: list[dict], me: str) -> tuple[dict, list[dict]]:
    names: dict[str, str] = {me: "me"}
    counter = [0]

    def who(u: str) -> str:
        if u not in names:
            names[u] = f"u{len(names)}"
        return names[u]

    def body(b: str, system: bool) -> str:
        b = b or ""
        if system:  # системные ноты: тип события важен (_SYS_KEEP), содержимое — нет
            m = re.search(
                r"approved|marked .*?(draft|ready)|merged|closed|reopened|resolved|changed this line|added \d+ commits?",
                b,
                re.I,
            )
            return m.group(0) if m else "system event"
        counter[0] += 1
        out = f"реплика {counter[0]}"
        if "@qwen" in b.lower():
            out = "@qwen " + out
        if "🤖" in b:
            out += "\n\n🤖 _Ответ подготовлен: ИИ-ассистент · AI-generated_"
        tags = _KEEP.findall(b)
        return out + ("\n" + "\n".join(tags) if tags else "")

    paths: dict[str, str] = {}

    def path(p):
        if not p:
            return p
        if p not in paths:
            ext = os.path.splitext(p)[1]
            paths[p] = f"src/file{len(paths) + 1}{ext}"
        return paths[p]

    out_disc = []
    for i, d in enumerate(disc, 1):
        notes = []
        for j, n in enumerate(d.get("notes") or [], 1):
            pos = n.get("position") or None
            if pos:
                pos = {
                    k: (path(pos.get(k)) if k.endswith("_path") else pos.get(k))
                    for k in ("new_path", "old_path", "new_line", "old_line")
                }
            notes.append(
                {
                    "id": i * 100 + j,
                    "system": bool(n.get("system")),
                    "resolvable": bool(n.get("resolvable")),
                    "resolved": bool(n.get("resolved")),
                    "author": {"username": who(n["author"]["username"])},
                    "body": body(n.get("body"), bool(n.get("system"))),
                    "position": pos,
                }
            )
        out_disc.append({"id": f"d{i:03d}", "individual_note": bool(d.get("individual_note")), "notes": notes})
    out_mr = {
        "iid": 1,
        "title": "MR title",
        "description": "MR description",
        "author": {"username": who(mr["author"]["username"])},
        "assignees": [{"username": who(a["username"])} for a in mr.get("assignees") or []],
        "reviewers": [{"username": who(r["username"])} for r in mr.get("reviewers") or []],
        "source_branch": "feature/x",
        "target_branch": "dev",
        "web_url": "https://gitlab.example/g/p/-/merge_requests/1",
        "draft": bool(mr.get("draft")),
        "sha": "a" * 40,
        "has_conflicts": bool(mr.get("has_conflicts")),
        "blocking_discussions_resolved": mr.get("blocking_discussions_resolved", True),
        "head_pipeline": {"status": (mr.get("head_pipeline") or {}).get("status", ""), "sha": "a" * 40},
        "detailed_merge_status": mr.get("detailed_merge_status", ""),
        "updated_at": "2026-11-12T00:00:00Z",
    }
    return out_mr, out_disc


def main(ref: str, name: str) -> None:
    from orchestrator.core.services import GitlabLive
    from orchestrator.core.services.gitlab_api.live import parse_ref

    gl = GitlabLive()
    proj, iid = parse_ref(ref)
    mr = gl.cli.json("GET", f"/api/v4/projects/{gl._enc(proj)}/merge_requests/{iid}")
    mr_o, disc_o = anonymize(mr, gl._discussions(proj, iid), gl.me())
    dest = os.path.join(os.path.dirname(__file__), f"gitlab_{name}.json")
    with open(dest, "w", encoding="utf-8") as f:
        json.dump({"mr": mr_o, "discussions": disc_o}, f, ensure_ascii=False, indent=1)
    print(dest, len(disc_o), "discussions")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
