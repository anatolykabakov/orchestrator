"""Факты из Mattermost для дайджеста и джобы заездов (план, этап 2: D4, B1)."""

from __future__ import annotations

import re
import time

from orchestrator.services.bags import BAG_RE as BAG  # noqa: E402
_BOT = re.compile(r"(?i)bot$|-bot\b|informer")


def _me(mm) -> str:
    me = mm.me()
    return getattr(me, "username", "") or (me.get("username", "") if isinstance(me, dict) else "")


def unanswered_mentions(mm, hours: int = 24, limit: int = 40) -> list[str]:
    """Меня упомянули (не бот, не я), а в треде после этого моего ответа нет (D4: ~10 пингов в неделю)."""
    me = _me(mm)
    if not me:
        return []
    since = time.time() - hours * 3600
    out = []
    for p in mm.search(f"@{me}", limit=limit):
        if p["at"] < since or p.get("author") == me or _BOT.search(p.get("author") or ""):
            continue
        try:
            thread = mm.thread(p["post_id"])
        except Exception:  # noqa: BLE001
            thread = []
        if any(t.get("author") == me and t["at"] > p["at"] for t in thread):
            continue
        link = mm.permalink(p["post_id"]) if hasattr(mm, "permalink") else ""
        text = " ".join(p["text"].split())[:110]
        out.append(
            f"  {time.strftime('%d.%m %H:%M', time.localtime(p['at']))} {p['author']}: "
            + (f"[{text}]({link})" if link else text)
        )
    return out


def recent_bags(mm, hours: int = 24, limit: int = 40) -> list[dict]:
    """Бэги, которые люди назвали в MM за последние часы: [{bag, post_id, author, at}] (B1)."""
    since, out, seen = time.time() - hours * 3600, [], set()
    for p in mm.search(f"BAG_{time.strftime('%Y')}*", limit=limit):
        if p["at"] < since or _BOT.search(p.get("author") or ""):
            continue
        for b in BAG.findall(p["text"]):
            if b not in seen:
                seen.add(b)
                out.append({"bag": b, "post_id": p["post_id"], "author": p.get("author", ""), "at": p["at"]})
    return out
