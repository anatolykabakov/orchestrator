"""digest — actionable статус тикетов+MR (orchestra-стиль), тикет-центрично.

Поток: сигналы (Jira+GitLab) → ДЕТЕРМИНИРОВАННО классифицировать «у кого мяч» и
слинковать MR в тикет по ADAS-NNNNN → ОДИН qwen-батч на прозу → рендер по секциям,
тикет одним блоком с его цепочкой MR. Бакет считает код, строку пишет LLM.
"""

from __future__ import annotations

import re

from ..core import Produce
from ..core import registry

# меньше = срочнее
_URGENCY = {
    "waiting_author": 0,
    "stuck": 1,
    "ready": 2,
    "waiting_rereview": 3,
    "waiting_review": 4,
    "no_mr": 5,
    "draft": 6,
    "stale": 7,
}
# bucket -> (section_key, порядок, заголовок)
_SECTION = {
    "waiting_author": ("you", 0, "🔥 ЖДУТ ТЕБЯ"),
    "stuck": ("you", 0, "🔥 ЖДУТ ТЕБЯ"),
    "ready": ("you", 0, "🔥 ЖДУТ ТЕБЯ"),
    "no_mr": ("you", 0, "🔥 ЖДУТ ТЕБЯ"),
    "waiting_rereview": ("others", 1, "⏳ ЖДУТ ДРУГИХ"),
    "waiting_review": ("others", 1, "⏳ ЖДУТ ДРУГИХ"),
    "draft": ("drafts", 2, "📝 ДРАФТЫ / ЗАВИСИМОСТИ"),
    "stale": ("stale", 3, "💤 СТУХШИЕ"),
}
_MARK = {
    "waiting_author": "🔴",
    "stuck": "💤",
    "ready": "✅",
    "no_mr": "🆕",
    "waiting_rereview": "🟠",
    "waiting_review": "🟡",
    "draft": "📝",
    "stale": "💤",
}


# --- чистая доменная логика (офлайн-тесты) ---------------------------------
def classify_mr(s: dict) -> str:
    if s.get("draft"):
        return "draft"
    if s.get("has_conflicts") or s.get("ci") == "failed":
        return "waiting_author"
    if s.get("unresolved", 0) > 0:
        return "waiting_rereview" if s.get("last_by_me") else "waiting_author"
    if s.get("reviewers", 0) == 0 and s.get("approved", 0) == 0:
        return "stuck" if s.get("updated_days", 0) >= 2 else "waiting_review"
    if s.get("approved", 0) >= max(1, s.get("approvals_required", 1)) and s.get("ci") in (
        "success",
        "passed",
    ):
        return "ready"
    return "stale" if s.get("updated_days", 0) >= 7 else "waiting_review"


def ticket_bucket(status: str, mr_buckets: list[str]) -> str | None:
    """Бакет тикета = самый срочный из его MR; без MR — из Jira-статуса (или None=скрыть)."""
    if mr_buckets:
        return min(mr_buckets, key=urgency)
    st = (status or "").lower()
    if "need info" in st or "needs-info" in st:
        return "no_mr"
    if "progress" in st:
        return "no_mr"
    return None  # backlog / in-review без MR — не actionable, прячем


def extract_key(*texts: str) -> str:
    for t in texts:
        m = re.search(r"ADAS-\d+", t or "")
        if m:
            return m.group(0)
    return ""


def urgency(bucket: str) -> int:
    return _URGENCY.get(bucket, 9)


def build_units(tickets: list[dict], mrs: list[dict]) -> list[dict]:
    """Тикеты с цепочкой MR + orphan-MR; каждый — unit с бакетом (самый срочный)."""
    by_key: dict[str, list[dict]] = {}
    for r in mrs:
        by_key.setdefault(r["key"], []).append(r)
    units, seen = [], set()
    for t in tickets:
        k = t["id"]
        tmrs = sorted(by_key.get(k, []), key=lambda r: urgency(r["bucket"]))
        bucket = ticket_bucket(t.get("status", ""), [r["bucket"] for r in tmrs])
        if bucket is None:
            continue
        units.append(
            {
                "kind": "ticket",
                "key": k,
                "title": t.get("title", ""),
                "status": t.get("status", ""),
                "mrs": tmrs,
                "bucket": bucket,
            }
        )
        seen.add(k)
    for key, group in by_key.items():
        if key in seen:
            continue
        for r in group:  # MR без тикета в моём списке — отдельными юнитами
            units.append(
                {
                    "kind": "mr",
                    "key": key,
                    "title": r["title"],
                    "status": "",
                    "mrs": [r],
                    "bucket": r["bucket"],
                }
            )
    units.sort(key=lambda u: urgency(u["bucket"]))
    return units


# --- агенты ----------------------------------------------------------------
def _collect(ctx) -> list[dict]:
    gl = ctx.services.gitlab
    tickets = ctx.services.jira.poll()
    mrs = []
    for m in gl.open_mrs():
        sig = gl.mr_signals(m)
        sig["bucket"] = classify_mr(sig)
        sig["key"] = extract_key(sig.get("title", ""), m.get("branch", ""), sig["id"])
        mrs.append(sig)
    units = build_units(tickets, mrs)
    ctx.log.info(f"digest: тикетов {len(tickets)}, MR {len(mrs)}, юнитов {len(units)}")
    return units


@registry.agent("digest.narrate")
def narrate(ctx, units):
    """Один qwen-батч: строка «почему + что делать» на каждый MR и тикет-без-MR."""
    items = []  # (unit, mr|None)
    for u in units:
        if u["bucket"] == "stale":
            continue
        if u["mrs"]:
            for r in u["mrs"]:
                items.append((u, r))
        else:
            items.append((u, None))
    if not items:
        return units
    lines = []
    for i, (u, r) in enumerate(items, 1):
        if r is not None:
            lines.append(
                f"{i}) MR {r['id']} | bucket={r['bucket']} | ci={r.get('ci')} | "
                f"unresolved={r.get('unresolved')} | conflicts={r.get('has_conflicts')} | "
                f"approved={r.get('approved')}/{r.get('approvals_required')} | "
                f"reviewers={r.get('reviewers')} | days={r.get('updated_days')} | "
                f"{r.get('title', '')[:70]}"
            )
        else:
            lines.append(f"{i}) ТИКЕТ {u['key']} [{u['status']}] без MR | {u['title'][:70]}")
    prompt = (
        "Статус-ассистент. Для КАЖДОГО пункта ниже — ОДНА короткая строка по-русски: "
        "почему он в этом состоянии и что сделать дальше (конкретное действие, без воды). "
        "Формат строго `N) текст`.\n\n" + "\n".join(lines)
    )
    try:
        oc = getattr(ctx.services, "opencode", None)
        if oc is None:  # офлайн/тест без движка — без нарратива
            raise RuntimeError("opencode недоступен")
        out = oc.ask(prompt)
        notes = {}
        for ln in out.splitlines():
            m = re.match(r"\s*(\d+)\)\s*(.+)", ln)
            if m:
                notes[int(m.group(1))] = m.group(2).strip()
        for i, (u, r) in enumerate(items, 1):
            (r if r is not None else u)["note"] = notes.get(i, "")
    except Exception as e:  # noqa: BLE001
        ctx.log.warn(f"digest narrate: {type(e).__name__}: {e}")
    return units


@registry.agent("digest.render")
def render(ctx, units):
    from collections import Counter

    counts = Counter(u["bucket"] for u in units)
    you = sum(counts.get(b, 0) for b in ("waiting_author", "stuck", "ready", "no_mr"))
    others = counts.get("waiting_rereview", 0) + counts.get("waiting_review", 0)
    out = [
        f"СТАТУС · {sum(counts.values())} задач/MR     "
        f"🔥 ждут тебя {you} · ⏳ ждут других {others} · "
        f"📝 драфты {counts.get('draft', 0)} · 💤 {counts.get('stale', 0)}"
    ]
    for sec_key, _, title in sorted({v for v in _SECTION.values()}, key=lambda x: x[1]):
        sec_units = [u for u in units if _SECTION[u["bucket"]][0] == sec_key]
        if not sec_units:
            continue
        if sec_key == "stale":
            out.append(f"\n{title}: свёрнуто {len(sec_units)} (≥7 дн без движения)")
            continue
        out.append(f"\n{title}")
        for u in sec_units:
            if u["kind"] == "ticket":
                head = f"{u['key']}  {u['title'][:58]}"
                if not u["mrs"]:
                    head += f"   {_MARK.get(u['bucket'], '')} без MR"
                out.append(head)
                if not u["mrs"] and u.get("note"):
                    out.append(f"     → {u['note']}")
                for r in u["mrs"]:
                    out.append(
                        f"  {_MARK.get(r['bucket'], '')} {r['id'].split('/')[-1]}  "
                        f"{r.get('title', '')[:50]}"
                    )
                    if r.get("note"):
                        out.append(f"     → {r['note']}")
            else:
                r = u["mrs"][0]
                out.append(
                    f"  {_MARK.get(r['bucket'], '')} {r['id'].split('/')[-1]}  "
                    f"{r.get('title', '')[:50]}"
                )
                if r.get("note"):
                    out.append(f"     → {r['note']}")
    text = "\n".join(out)
    ctx.log.info(out[0])  # в лог — только шапка; полный текст печатает CLI
    # опциональная доставка в Mattermost (под acting-гейтом)
    target = ctx.settings.get("digest.notify_channel")
    mm = getattr(ctx.services, "mattermost", None)
    if target and mm and ctx.acting("post digest", target):
        mm.post(target, text)
    return {"digest": text, "counts": dict(counts)}


digest = registry.pipeline("digest", [Produce(_collect), narrate, render])
