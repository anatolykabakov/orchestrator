"""Бэклог доработок: находки → темы → проверка по правде → сводка раз в день (этап 1: код не трогает).

23.11: замечания ревью сессий (51 за день) разбирались руками, повторы — по памяти; нарушения здоровья LMB выглядели
правдоподобно, а почти все оказались ошибкой замера — поймали только сверкой с кадрами. Здесь — один бэклог на два
источника, у каждого своя «правда»:
- orc  — замечания ревью сессий (review.session.*): склейка в темы ходом модели; тема проверяется ПО КОДУ
  оркестратора (предпосылки с path:line, как verify ревью MR): подтверждено / уже исправлено / ложно / не доказано;
- node — нарушения требований на бегах (node_health.lmb.*): тема — требование; проверка ПО ДАННЫМ — снимок кадров
  вокруг окна (ширина пары J3, скачок центра J3, флаг перестроения, выход LMB): похоже на ошибку замера (переход /
  сбой J3) или кандидат в дефект LMB — его подтверждает человек (rrd), наружу (кейс/тикет LMB) — только с OK.
Состояние темы — ledger `backlog.<домен>.<id>`; сводка — один пост в день.
"""

from __future__ import annotations

import json
import re
import time

from orchestrator.core import Produce, registry
from orchestrator.agents import prompts

STATE = "backlog."
VERIFY_PER_RUN = 3  # проверок по коду за прогон — каждая ход модели
RECHECK_S = 7 * 86400
FRESH_S = 7 * 86400  # замечания старше — не в бэклог (отражают код до правок)
CHUNK = 30  # замечаний на один ход склейки  # вердикт по теме старше недели — перепроверить, если пришли новые находки


def _themes(ctx, domain: str) -> dict[str, dict]:
    out = {}
    for k, v in ctx.ledger.states(f"{STATE}{domain}.").items():
        try:
            out[k[len(STATE) + len(domain) + 1 :]] = json.loads(v)
        except ValueError:
            continue
    return out


def _save(ctx, domain: str, tid: str, t: dict) -> None:
    if not ctx.dry_run:
        ctx.ledger.set_state(f"{STATE}{domain}.{tid}", json.dumps(t, ensure_ascii=False))


def _slug(text: str) -> str:
    s = re.sub(r"[^a-zа-я0-9]+", "-", text.lower()).strip("-")
    return s[:48] or f"t{int(time.time())}"


# --- orc: замечания ревью сессий ---------------------------------------------------------------------------
def _new_findings(ctx) -> list[dict]:
    out = []
    for k, v in ctx.ledger.states("review.session.").items():
        sid = k[len("review.session.") :]
        if ctx.ledger.done("backlog_ingest", sid):
            continue
        try:
            r = json.loads(v or "{}")
        except ValueError:
            continue
        if r.get("at", 0) < time.time() - FRESH_S:  # старое — до нынешних правок: только пометить
            if not ctx.dry_run:
                ctx.ledger.mark("backlog_ingest", sid)
            continue
        for f in r.get("findings") or []:
            out.append({**f, "sid": sid, "name": r.get("name", ""), "at_ts": r.get("at", 0)})
        if not ctx.dry_run:
            ctx.ledger.mark("backlog_ingest", sid)
    return out


def _assign(ctx, findings: list[dict], themes: dict[str, dict]) -> dict[int, tuple[str, str]]:
    """Ход модели: каждая находка → существующая тема или новая (id, заголовок)."""
    if not findings:
        return {}
    known = (
        "\n".join(f"- {tid}: {t['title']} (куда: {t.get('where') or '—'})" for tid, t in themes.items()) or "(тем нет)"
    )
    items = "\n".join(
        f"#{n} [{f.get('severity')}] {f.get('evidence', '')[:300]} → {f.get('fix', '')[:200]} (куда: {f.get('where') or '—'})"
        for n, f in enumerate(findings, 1)
    )
    data = ctx.services.opencode.ask_json(prompts.render("backlog.assign", themes=known, items=items), timeout=900)
    out = {}
    for a in (data or {}).get("items") or [] if isinstance(data, dict) else []:
        try:
            n = int(a.get("n"))
        except (TypeError, ValueError):
            continue
        tid = str(a.get("theme") or "").strip()
        title = str(a.get("title") or "").strip()
        if tid in themes:
            out[n] = (tid, themes[tid]["title"])
        elif title:
            out[n] = (_slug(title), title)
    return out


PENDING = "backlog_pending.orc"  # замечания без темы (склейка не ответила) — в следующий прогон


def ingest_orc(ctx) -> int:
    try:
        pending = ctx.ledger.get_json(PENDING, [])
    except ValueError:
        pending = []
    findings = pending + _new_findings(ctx)
    themes = _themes(ctx, "orc")
    pick: dict[int, tuple[str, str]] = {}
    for i in range(0, len(findings), CHUNK):
        part = _assign(ctx, findings[i : i + CHUNK], themes)
        for n, (tid, title) in part.items():
            pick[i + n] = (tid, title)
            themes.setdefault(tid, {"title": title, "where": "", "count": 0, "examples": [], "first": time.time()})
    added, left = 0, []
    for n, f in enumerate(findings, 1):
        if n not in pick:  # 23.11: без темы заводилась тема по категории («tools») — ждёт следующей склейки
            left.append(f)
            continue
        tid, title = pick[n]
        t = themes.setdefault(
            tid, {"title": title, "where": f.get("where", ""), "count": 0, "examples": [], "first": time.time()}
        )
        t["count"] += 1
        t["last"] = time.time()
        t["fresh"] = True
        t["where"] = t.get("where") or f.get("where", "")
        t["examples"] = (
            t["examples"] + [f"{f.get('name', '')}: {f.get('evidence', '')[:200]} → {f.get('fix', '')[:160]}"]
        )[-6:]
        added += 1
    for tid, t in themes.items():
        if t["count"]:
            _save(ctx, "orc", tid, t)
    if not ctx.dry_run:
        ctx.ledger.set_state(PENDING, json.dumps(left[-200:], ensure_ascii=False))
    return added


def merge_orc(ctx) -> int:
    """Ход модели по всем заголовкам тем: дубли (одна причина, одно место правки) → в одну тему.
    23.11: склейка идёт пачками по 30, и каждая пачка заводила свои темы — 235 замечаний дали 68 тем."""
    themes = _themes(ctx, "orc")
    if len(themes) < 2:
        return 0
    ids = sorted(themes)  # модели — номера, не id: русские слаги она переводила и возвращала несуществующие
    listing = "\n".join(
        f"#{n} {themes[tid]['title']} (×{themes[tid]['count']}, куда: {themes[tid].get('where') or '—'})"
        for n, tid in enumerate(ids, 1)
    )

    def _id(x):
        try:
            n = int(str(x).lstrip("#"))
        except ValueError:
            return ""
        return ids[n - 1] if 1 <= n <= len(ids) else ""

    data = ctx.services.opencode.ask_json(prompts.render("backlog.merge", themes=listing), timeout=900)
    groups = (data or {}).get("groups") if isinstance(data, dict) else None
    merged = 0
    for g in groups or []:
        if not isinstance(g, dict):
            continue
        into = _id(g.get("into"))
        src = [s for s in map(_id, g.get("from") or []) if s in themes and s != into]
        if into not in themes or not src:
            continue
        t = themes[into]
        if g.get("title"):
            t["title"] = str(g["title"]).strip()[:120]
        for s in src:
            o = themes.pop(s)
            t["count"] += o.get("count", 0)
            t["examples"] = (t.get("examples", []) + o.get("examples", []))[-6:]
            t["first"] = min(t.get("first", time.time()), o.get("first", time.time()))
            t["last"] = max(t.get("last", 0), o.get("last", 0))
            t["fresh"] = t.get("fresh") or o.get("fresh")
            t["where"] = t.get("where") or o.get("where", "")
            if not ctx.dry_run:
                ctx.ledger.del_state(f"{STATE}orc.{s}")
            merged += 1
        if t.get("verdict") in ("fixed", "false") and t["fresh"]:
            t["verdict_at"] = 0  # в тему влились свежие находки — закрытый вердикт перепроверить
        _save(ctx, "orc", into, t)
    return merged


def _verify_orc(ctx, tid: str, t: dict) -> None:
    """Ход модели в коде оркестратора: тема — правда ли сейчас (предпосылки с path:line)."""
    from orchestrator.agents.taskctx import READER

    final, _ = ctx.services.opencode.run(
        prompts.render(
            "backlog.verify",
            title=t["title"],
            where=t.get("where") or "—",
            examples="\n".join(f"- {e}" for e in t["examples"][-4:]),
        ),
        cwd="/workspace/atom/orchestrator",
        agent=READER,
        timeout=1200,
    )
    from orchestrator.services.engines.opencode import _extract_json

    d = _extract_json(final) if final else None
    d = d if isinstance(d, dict) else {}
    if not d:  # 26.11 (ревью): сорванный ход писался вердиктом «не доказано», и тема больше не проверялась
        ctx.log.info(f"backlog: проверка темы {tid} не ответила — повторю следующим прогоном")
        return
    verdict = str(d.get("verdict") or "").lower()
    prem = d.get("premises") if isinstance(d.get("premises"), list) else []
    if verdict == "confirmed" and any(isinstance(p, dict) and not p.get("ref") for p in prem):
        verdict = "unproven"  # подтверждено без решающего звена — не факт
    t.update(
        verdict=verdict or "unproven",
        why=str(d.get("why") or "")[:400],
        evidence=str(d.get("evidence") or "")[:400],
        verdict_at=time.time(),
        fresh=False,
    )


def verify_orc(ctx) -> int:
    themes = _themes(ctx, "orc")
    due = [
        (tid, t)
        for tid, t in themes.items()
        if t.get("fresh")
        and (
            not t.get("verdict_at") or time.time() - t["verdict_at"] > RECHECK_S or t.get("verdict") in ("", "unproven")
        )
    ]
    due.sort(key=lambda x: -x[1]["count"])
    for tid, t in due[:VERIFY_PER_RUN]:
        try:
            _verify_orc(ctx, tid, t)
        except Exception as e:  # noqa: BLE001 — проверка одной темы не валит прогон
            ctx.log.info(f"backlog: проверка темы {tid} не состоялась ({type(e).__name__})")
            continue
        _save(ctx, "orc", tid, t)
    return min(len(due), VERIFY_PER_RUN)


# --- node: нарушения на бегах -----------------------------------------------------------------------------
def ingest_node(ctx) -> int:
    themes = _themes(ctx, "node")
    n = 0
    for k, v in ctx.ledger.states("node_health.lmb.").items():
        bag = k[len("node_health.lmb.") :]
        try:
            r = json.loads(v)
        except ValueError:
            continue
        for q in r.get("reqs") or []:
            if q.get("verdict") not in ("нарушено", "известно"):
                continue
            t = themes.setdefault(q["id"], {"title": q.get("title", ""), "count": 0, "bags": {}, "first": time.time()})
            if bag in t["bags"]:
                continue
            ev = (r.get("evidence") or {}).get(q["id"]) or []
            t["bags"][bag] = {"versions": r.get("versions") or [], "known": q["verdict"] == "известно", "evidence": ev}
            t["count"] += 1
            t["last"] = time.time()
            t["deviation"] = q.get("deviation", "")
            t["verdict"] = _node_verdict(t)
            n += 1
    for tid, t in themes.items():
        _save(ctx, "node", tid, t)
    return n


def _node_verdict(t: dict) -> str:
    """По снимкам кадров: известно / похоже на ошибку замера / кандидат в дефект LMB (подтвердить по rrd)."""
    if t.get("deviation"):
        return "known"
    evs = [e for b in t["bags"].values() for e in b.get("evidence") or []]
    if evs and all(e.get("suspect") for e in evs):
        return "measure_suspect"
    return "lmb_candidate" if evs else "unchecked"


# --- сводка ---------------------------------------------------------------------------------------------
_ORC_MARK = {
    "confirmed": "🔴 подтверждено",
    "fixed": "✅ уже исправлено",
    "false": "⚪ ложно",
    "unproven": "❔ не доказано",
}
_NODE_MARK = {
    "known": "⚪ известное отклонение",
    "measure_suspect": "🟡 похоже на ошибку замера",
    "lmb_candidate": "🔴 кандидат в дефект LMB — подтвердить по rrd",
    "unchecked": "❔ без снимка кадров",
}


def digest(ctx) -> str:
    orc = sorted(_themes(ctx, "orc").items(), key=lambda x: (-x[1]["count"], x[0]))
    node = sorted(_themes(ctx, "node").items(), key=lambda x: (-x[1]["count"], x[0]))
    lines = ["🛠 **Бэклог доработок**"]
    open_orc = [(tid, t) for tid, t in orc if t.get("verdict") not in ("fixed", "false")]
    lines.append(f"**Оркестратор** — тем {len(orc)}, открытых {len(open_orc)}:")
    for tid, t in open_orc[:7]:
        mark = _ORC_MARK.get(t.get("verdict") or "", "⏳ не проверено")
        why = f" — {t['why'][:160]}" if t.get("why") else ""
        lines.append(f"- {mark} · {t['title']} (×{t['count']}{', ' + t['where'] if t.get('where') else ''}){why}")
    if node:
        lines.append(f"**Здоровье LMB** — требований с нарушениями {len(node)}:")
        for tid, t in node[:7]:
            lines.append(f"- {_NODE_MARK.get(t.get('verdict'), '❔')} · {tid} «{t['title']}» — бегов {t['count']}")
    return "\n".join(lines)


@registry.agent("backlog.run")
def run(ctx, _p):
    a = ingest_orc(ctx)
    m = merge_orc(ctx) if a else 0
    v = verify_orc(ctx)
    b = ingest_node(ctx)
    ctx.log.info(f"backlog: замечаний в темы {a}, слито тем {m}, проверено тем {v}, нарушений на бегах {b}")
    return {"orc_added": a, "orc_merged": m, "orc_verified": v, "node_added": b}


@registry.agent("backlog.daily")
def daily(ctx, _p):
    text = digest(ctx)
    ctx.report("backlog", text, once=f"backlog:{time.strftime('%Y-%m-%d')}")
    return {"text": text}


backlog = registry.pipeline("backlog", [Produce(lambda ctx: None), run])
backlog_daily = registry.pipeline("backlog_daily", [Produce(lambda ctx: None), daily])
