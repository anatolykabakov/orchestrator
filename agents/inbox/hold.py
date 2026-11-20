"""inbox/hold — пауза на весь MR: ревьюер или я попросили пока ничего не править.

20.11, appware!375: Роман написал «не стоит чинить ничего пока» (общий коммент), триаж отдал этот тред мне, но
остальные треды разбирал по одному — и демон взялся править пять из них. Пауза — на MR целиком: gitlab-comments
и fix-pipeline его пропускают. Снимается сама, когда в треде паузы появилась новая реплика (или тред закрыт):
тогда триаж решает заново.
"""

from __future__ import annotations

import json
import time

HOLD = "hold"


def _key(mr_id: str) -> str:
    return f"mr.hold.{mr_id}"


def get(ctx, mr_id: str) -> dict:
    try:
        return json.loads(ctx.ledger.get_state(_key(mr_id), "") or "{}")
    except ValueError:
        return {}


def put(ctx, mr: dict, t: dict, why: str) -> None:
    if ctx.dry_run:
        return
    ctx.ledger.set_state(
        _key(mr["id"]),
        json.dumps(
            {
                "thread": t["id"],
                "note": str(t.get("last_note_id", "")),
                "who": t.get("last_author") or t.get("author") or "",
                "why": why,
                "at": time.time(),
            },
            ensure_ascii=False,
        ),
    )


def put_manual(ctx, mr_id: str, why: str, who: str = "владелец") -> None:
    """Пауза без треда (MR отложен: план Б и т. п.) — держится до clear."""
    if not ctx.dry_run:
        ctx.ledger.set_state(
            _key(mr_id),
            json.dumps({"thread": "", "note": "", "who": who, "why": why, "at": time.time()}, ensure_ascii=False),
        )


def clear(ctx, mr_id: str) -> None:
    if not ctx.dry_run:
        ctx.ledger.set_state(_key(mr_id), "")


def active(ctx, mr: dict) -> dict:
    """Пауза в силе → {thread, note, who, why}; в треде паузы новая реплика / тред закрыт — снять, {}."""
    h = get(ctx, mr["id"])
    if not h:
        return {}
    if not h.get("thread"):  # ручная пауза (без треда) — до явного снятия (clear)
        return h
    gl = ctx.services.gitlab
    try:
        threads = gl.unresolved_threads(mr["id"])
    except Exception:  # noqa: BLE001 — GitLab не ответил: пауза в силе
        return h
    t = next((x for x in threads if x["id"] == h.get("thread")), None)
    if t is None or str(t.get("last_note_id", "")) != h.get("note"):
        ctx.log.info(f"{mr['id']}: пауза снята — в треде {h.get('thread', '')[:8]} новое (или тред закрыт)")
        clear(ctx, mr["id"])
        return {}
    return h
