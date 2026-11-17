"""watch — опросчик моей работы (GitLab, Jira) → события (core/events); events — диспетчер; обработчики сценариев.

Снимок моих открытых MR и тикетов сравнивается с прошлым (state watch.mr.<id> / watch.ticket.<KEY>); разница —
события: новый head, статус CI, статус мержа, MR влит/закрыт, тикет появился / сменил статус / ушёл. Первый снимок
событий не даёт (иначе после перезапуска — лавина «новых»), кроме mr.new / ticket.new для действительно новых.

Обработчики:
- mr.head → откат пина сабмодуля (care/scenarios.check) — вместо отдельного опроса;
- mr.merged → задачи, которые ждали этот MR (care/task_wait), продолжаются сразу, а не через 30 мин;
- изменения тикета / MR тикета → пересчёт шагов «до закрытия» (care/close_plan.one, без хода модели, если есть MR).
"""

from __future__ import annotations

import json
import time

from ...core import Produce, events, registry
from ...services import units

MY_OPEN = "assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC"


def _get(ctx, key: str) -> dict | None:
    raw = ctx.ledger.get_state(key, None)
    if raw is None:
        return None
    try:
        return json.loads(raw or "{}")
    except ValueError:
        return {}


def _put(ctx, key: str, val: dict | None) -> None:
    if not ctx.dry_run:
        ctx.ledger.set_state(key, json.dumps(val, ensure_ascii=False) if val is not None else "")


@registry.agent("watch.poll")
def poll(ctx, _p) -> dict:
    gl, jira = ctx.services.gitlab, ctx.services.jira
    n = 0
    try:
        mrs = [m for m in (gl.open_mrs() if gl is not None and hasattr(gl, "open_mrs") else []) if m.get("mine")]
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"watch: MR не прочитаны ({type(e).__name__})")
        mrs = None
    if mrs is not None:
        n += _watch_mrs(ctx, gl, mrs)
    try:
        tickets = jira.search(MY_OPEN, limit=50) if jira is not None and hasattr(jira, "search") else None
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"watch: тикеты не прочитаны ({type(e).__name__})")
        tickets = None
    if tickets is not None:
        n += _watch_tickets(ctx, tickets)
    ctx.log.info(f"watch: событий {n}")
    return {"events": n}


def _watch_mrs(ctx, gl, mrs: list[dict]) -> int:
    n = 0
    first = ctx.ledger.get_state("watch.started.mr", None) is None
    seen = set()
    for m in mrs:
        seen.add(m["id"])
        unit = units.unit(m)
        now = {
            "sha": m.get("sha", ""),
            "pipeline": (m.get("pipeline") or {}).get("status", ""),
            "merge": m.get("merge_status", ""),
            "title": m.get("title", ""),
            "unit": unit,
        }
        key = f"watch.mr.{m['id']}"
        old = _get(ctx, key)
        changed = old is not None and any(now[f] != old.get(f) for f in ("sha", "pipeline", "merge"))
        now["seq"] = (old or {}).get("seq", 0) + (
            1 if changed else 0
        )  # номер изменения: повторный переход — новое событие
        short, url = m["id"].rsplit("/", 1)[-1], m.get("web_url", "")
        if old is None:
            if not first:
                n += bool(
                    events.emit(
                        ctx,
                        "MR",
                        unit,
                        "mr.new",
                        f"mr.new:{m['id']}",
                        {"mr": _mr(m)},
                        f"{short}: новый MR «{now['title'][:60]}»",
                        url,
                    )
                )
        else:
            if now["sha"] and now["sha"] != old.get("sha"):
                n += bool(
                    events.emit(
                        ctx,
                        "MR",
                        unit,
                        "mr.head",
                        f"mr.head:{m['id']}:{now['sha']}",
                        {"mr": _mr(m)},
                        f"{short}: новый head {now['sha'][:9]}",
                        url,
                    )
                )
            if now["pipeline"] and now["pipeline"] != old.get("pipeline"):
                n += bool(
                    events.emit(
                        ctx,
                        "CI",
                        unit,
                        "mr.pipeline",
                        f"mr.pipeline:{m['id']}:{now['sha']}:{now['pipeline']}:{now['seq']}",
                        {"mr": _mr(m), "status": now["pipeline"], "was": old.get("pipeline", "")},
                        f"{short}: CI {old.get('pipeline') or '—'} → {now['pipeline']}",
                        url,
                    )
                )
            if now["merge"] and now["merge"] != old.get("merge"):
                n += bool(
                    events.emit(
                        ctx,
                        "MR",
                        unit,
                        "mr.merge_status",
                        f"mr.merge:{m['id']}:{now['sha']}:{now['merge']}:{now['seq']}",
                        {"mr": _mr(m), "status": now["merge"], "was": old.get("merge", "")},
                        f"{short}: мерж {old.get('merge') or '—'} → {now['merge']}",
                        url,
                    )
                )
        _put(ctx, key, now)
    for skey, val in ctx.ledger.states("watch.mr.").items():
        mid = skey[len("watch.mr.") :]
        if not val or mid in seen:
            continue
        old = _get(ctx, skey) or {}
        proj, _, iid = mid.rpartition("!")
        try:
            state = (gl.mr_state(proj, int(iid)) or {}).get("state", "")
        except Exception:  # noqa: BLE001
            continue
        if state not in ("merged", "closed"):
            continue  # открыт, просто не попал в снимок (сбой опроса, снят assignee) — база остаётся
        if state in ("merged", "closed"):
            n += bool(
                events.emit(
                    ctx,
                    "MR",
                    old.get("unit") or f"mr:{mid}",
                    f"mr.{state}",
                    f"mr.{state}:{mid}",
                    {"mr": {"id": mid, "project": proj}},
                    f"{mid.rsplit('/', 1)[-1]}: {'влит' if state == 'merged' else 'закрыт без мержа'}",
                )
            )
        _put(ctx, skey, None)
    if first and not ctx.dry_run:
        ctx.ledger.set_state("watch.started.mr", "1")
    return n


def _watch_tickets(ctx, tickets: list[dict]) -> int:
    n = 0
    first = ctx.ledger.get_state("watch.started.ticket", None) is None
    seen = set()
    for t in tickets:
        key = t.get("key") or t.get("id")
        if not key:
            continue
        seen.add(key)
        skey = f"watch.ticket.{key}"
        old = _get(ctx, skey)
        now = {"status": t.get("status", ""), "title": t.get("summary", "")}
        now["seq"] = (old or {}).get("seq", 0) + (1 if old is not None and now["status"] != old.get("status") else 0)
        if old is None:
            if not first:
                n += bool(
                    events.emit(
                        ctx,
                        "Jira",
                        key,
                        "ticket.new",
                        f"ticket.new:{key}:{_stamp()}",
                        {"ticket": key},
                        f"новая задача на мне: «{now['title'][:60]}» [{now['status']}]",
                    )
                )
        elif now["status"] and now["status"] != old.get("status"):
            n += bool(
                events.emit(
                    ctx,
                    "Jira",
                    key,
                    "ticket.status",
                    f"ticket.status:{key}:{now['status']}:{now['seq']}",
                    {"ticket": key, "status": now["status"], "was": old.get("status", "")},
                    f"статус {old.get('status') or '—'} → {now['status']}",
                )
            )
        _put(ctx, skey, now)
    for skey, val in ctx.ledger.states("watch.ticket.").items() if tickets else []:  # пустой ответ — не «всё ушло»
        key = skey[len("watch.ticket.") :]
        if val and key not in seen:
            n += bool(
                events.emit(
                    ctx,
                    "Jira",
                    key,
                    "ticket.gone",
                    f"ticket.gone:{key}:{_stamp()}",
                    {"ticket": key},
                    "задача закрыта или снята с меня",
                )
            )
            _put(ctx, skey, None)
    if first and not ctx.dry_run:
        ctx.ledger.set_state("watch.started.ticket", "1")
    return n


def _stamp() -> str:
    """Метка времени в ключ события, которое может повториться (тикет снова на мне / снова снят)."""
    return str(int(time.time()))


def _mr(m: dict) -> dict:
    return {
        k: m[k] for k in ("id", "project", "branch", "target", "title", "web_url", "mine", "sha", "author") if k in m
    }


@registry.agent("events.dispatch")
def dispatch(ctx, _p) -> dict:
    out = events.dispatch(ctx)
    if out:
        ctx.log.info(f"events: обработано {len(out)}: " + ", ".join(f"{e['kind']} {e['unit']}" for e in out[:8]))
    return {"handled": len(out)}


watch = registry.pipeline("watch", [Produce(lambda ctx: None), poll])
events_pipeline = registry.pipeline("events", [Produce(lambda ctx: None), dispatch])


# --- обработчики ---------------------------------------------------------------------------------------------
@events.on("mr.head")
def pins_on_head(ctx, ev) -> str:
    from .scenarios import check

    mr = ev["payload"].get("mr") or {}
    if not mr.get("sha") or ctx.ledger.done("scenario.pins", f"{mr['id']}@{mr['sha']}"):
        return ""
    r = check(ctx, mr)
    return f"откатов пина {r.get('rollbacks', 0)}" if r.get("rollbacks") else ""


@events.on("mr.merged")
def resume_waiting(ctx, ev) -> str:
    from . import task_wait as TW

    mid = (ev["payload"].get("mr") or {}).get("id") or ev["key"].split(":", 1)[-1]
    hit = [it for it in TW.select(ctx, None) if mid in (it.get("mrs") or [])]
    done = [TW.check(ctx, it) for it in hit]
    return f"продолжено задач {sum(1 for d in done if d.get('resumed'))}" if hit else ""


@events.on("mr.bump")
def resume_on_bump(ctx, ev) -> str:
    """Поднят пин зависимости в MR задачи, а план / ожидание задачи упоминает этот пакет (поле adas-spec, релиз
    navigation) — отложенные шаги можно делать: продолжение задачи в очередь (как после мержа, care/task_wait).
    ADAS-52713: пин adas-spec подняли до mr-159, детектор input_status в !182 ждал именно его."""
    from ...agents.inbox import queue
    from . import task_wait as TW

    key = ev.get("unit") or ""
    if not key or key.startswith("mr:"):
        return ""
    plan, wait = units.get(ctx.ledger, key, "plan"), units.get(ctx.ledger, key, "wait")
    text = " ".join(
        str(x or "")
        for x in (
            plan.get("needs"),
            wait.get("needs"),
            " ".join(str(s.get("action") or s.get("title") or "") for s in plan.get("steps") or []),
        )
    )
    hit = [d for d in ev["payload"].get("deps") or [] if d.get("name") and d["name"].lower() in text.lower()]
    if not hit:
        return ""
    what = ", ".join(f"{d['name']} → {d['ver']}" + (f"@{d['chan']}" if d.get("chan") else "") for d in hit)
    mr = (ev["payload"].get("mr") or {}).get("id", "")
    why = f"поднят пин {what} в {mr} — то, чего ждали отложенные шаги; продолжай задачу"
    wid = queue.enqueue(
        ctx, TW.RESUME_KIND, f"{key}@bump:{ev['key'].rsplit(':', 1)[-1]}", {"ticket": key, "request": why}
    )
    if wid:
        ctx.report(key, f"поднят пин {what} — продолжение задачи в очереди")
    return f"продолжение задачи ({what})" if wid else ""


@events.on("ticket.status")
@events.on("mr.pipeline")
@events.on("mr.merge_status")
@events.on("mr.merged")
def refresh_close(ctx, ev) -> str:
    from . import close_plan

    unit = ev.get("unit") or ""
    if not unit or unit.startswith("mr:"):
        return ""
    row = (
        next((r for r in ctx.services.jira.search(f"key = {unit}", limit=1)), None)
        if hasattr(ctx.services.jira, "search")
        else None
    )
    if not row or row.get("status_category") == "done":
        return ""
    epic = row.get("type") == "Epic"
    r = close_plan.one(ctx, {**row, "kind": "epic" if epic else "task", **({"mine": True} if epic else {})})
    return f"шагов до закрытия {len(r.get('steps') or [])}"


@events.on("ticket.gone")
def forget_close(ctx, ev) -> str:
    """Задача закрыта или снята с меня — её шаги до закрытия больше не мои (дайджест их не показывает)."""
    unit = ev.get("unit") or ""
    if units.get(ctx.ledger, unit, "close"):
        units.put(ctx.ledger, unit, "close", None, dry=ctx.dry_run)
        units.put(ctx.ledger, unit, "close_model", None, dry=ctx.dry_run)
        return "шаги до закрытия сняты"
    return ""
