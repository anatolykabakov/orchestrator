"""watch — опросчик моей работы (GitLab, Jira) → события (core/events). Обработчики — agents/events/handlers.

Снимок моих открытых MR, MR на ревью и тикетов сравнивается с прошлым (state watch.mr.<id> / watch.rv.<id> /
watch.ticket.<KEY>); разница — события. Правила:
* первый снимок событий не даёт (иначе после перезапуска — лавина «новых»), кроме mr.new / ticket.new для новых;
* транзитный статус мержа (checking, unchecked…) не событие и не запоминается — GitLab пересчитывает;
* MR пропал из снимка — событие, только если GitLab подтвердил «влит» / «закрыт» (сбой опроса — не «всё ушло»);
* пустой список тикетов — не «все ушли»;
* повторный переход (ещё раз красный CI, ещё раз тот же статус) — новое событие: в ключе номер изменения seq;
* dry — события только в лог, снимок не пишется.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from orchestrator.core import events
from orchestrator.core.services import units

MY_OPEN = "assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC"
_TRANSIENT_MERGE = {"checking", "unchecked", "preparing", "approvals_syncing"}  # GitLab пересчитывает — не событие


@dataclass
class Event:
    """Аргументы core/events.emit: источник, единица работы, вид, ключ дедупа, данные, строка в журнал, ссылка."""

    source: str
    unit: str
    kind: str
    key: str
    payload: dict = field(default_factory=dict)
    text: str = ""
    link: str = ""
    clears: str = ""  # снимок, который снять ПОСЛЕ записи события: сбой emit — следующий опрос увидит снова


def poll(ctx, _p) -> dict:
    gl, jira = ctx.services.gitlab, ctx.services.jira
    n = 0
    try:
        mrs = [m for m in gl.open_mrs() if m.get("mine")]
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"watch: MR не прочитаны ({type(e).__name__})")
        mrs = None
    if mrs is not None:
        n += _watch_mrs(ctx, gl, mrs)
    try:
        n += _watch_review(ctx, gl)
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"watch: MR на ревью не прочитаны ({type(e).__name__})")
    try:
        tickets = jira.search(MY_OPEN, limit=50)
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"watch: тикеты не прочитаны ({type(e).__name__})")
        tickets = None
    if tickets is not None:
        n += _watch_tickets(ctx, tickets)
    ctx.log.info(f"watch: событий {n}")
    return {"events": n}


def dispatch(ctx, _p) -> dict:
    out = events.dispatch(ctx)
    if out:
        ctx.log.info(f"events: обработано {len(out)}: " + ", ".join(f"{e['kind']} {e['unit']}" for e in out[:8]))
    return {"handled": len(out)}


# --- мои MR ------------------------------------------------------------------------------------------------------
def _watch_mrs(ctx, gl, mrs: list[dict]) -> int:
    first = ctx.ledger.get_state("watch.started.mr", None) is None
    n = 0
    for m in mrs:
        key = f"watch.mr.{m['id']}"
        old, now = _get(ctx, key), _mr_snapshot(m)
        changed = old is not None and any(now[f] != old.get(f) for f in ("sha", "pipeline", "merge"))
        now["seq"] = (old or {}).get("seq", 0) + int(changed)  # номер изменения: повторный переход — новое событие
        if old is not None and now["merge"] in _TRANSIENT_MERGE:
            # 26.11 (ревью сессий): mergeable ↔ checking ↔ mergeable — ~40 событий за неделю, каждое будило
            # fix-pipeline и refresh_close в Jira (429). Транзитный статус не запоминаем и не эмитим
            now["merge"] = old.get("merge", "")
        n += _emit(ctx, _mr_events(m, old, now) if old is not None else [] if first else [_mr_new(m, now)])
        _put(ctx, key, now)
    n += _emit(ctx, _gone_mrs(ctx, gl, {m["id"] for m in mrs}))
    if first and not ctx.dry_run:
        ctx.ledger.set_state("watch.started.mr", "1")
    return n


def _mr_snapshot(m: dict) -> dict:
    return {
        "sha": m.get("sha", ""),
        "pipeline": (m.get("pipeline") or {}).get("status", ""),
        "merge": m.get("merge_status", ""),
        "notes": m.get("notes_count"),
        "title": m.get("title", ""),
        "unit": units.unit(m),
    }


def _mr_new(m: dict, now: dict) -> Event:
    short = m["id"].rsplit("/", 1)[-1]
    text = f"{short}: новый MR «{now['title'][:60]}»"
    return Event("MR", now["unit"], "mr.new", f"mr.new:{m['id']}", {"mr": _mr(m)}, text, m.get("web_url", ""))


def _mr_events(m: dict, old: dict, now: dict) -> list[Event]:
    """Изменения MR против прошлого снимка → события: head, CI, реплики, статус мержа."""
    mid, sha, seq = m["id"], now["sha"], now["seq"]
    short = mid.rsplit("/", 1)[-1]

    def ev(kind, key, text, source="MR", **extra):
        return Event(source, now["unit"], kind, key, {"mr": _mr(m), **extra}, text, m.get("web_url", ""))

    out = []
    if sha and sha != old.get("sha"):
        out.append(ev("mr.head", f"mr.head:{mid}:{sha}", f"{short}: новый head {sha[:9]}"))
    ci, was_ci = now["pipeline"], old.get("pipeline", "")
    if ci and ci != was_ci:
        text = f"{short}: CI {was_ci or '—'} → {ci}"
        out.append(ev("mr.pipeline", f"mr.pipeline:{mid}:{sha}:{ci}:{seq}", text, "CI", status=ci, was=was_ci))
    if now["notes"] is not None and old.get("notes") is not None and now["notes"] > old["notes"]:
        out.append(
            ev("mr.note", f"mr.note:{mid}:{now['notes']}", f"{short}: новых реплик {now['notes'] - old['notes']}")
        )
    merge, was_merge = now["merge"], old.get("merge", "")
    if merge and merge != was_merge:
        text = f"{short}: мерж {was_merge or '—'} → {merge}"
        out.append(ev("mr.merge_status", f"mr.merge:{mid}:{sha}:{merge}:{seq}", text, status=merge, was=was_merge))
    return out


def _gone_mrs(ctx, gl, seen: set[str]) -> list[Event]:
    """MR из прошлых снимков, которых нет в текущем: влит / закрыт — событие и снимок снят; открыт (сбой опроса,
    снят assignee) — база остаётся."""
    out = []
    for skey, val in ctx.ledger.states("watch.mr.").items():
        mid = skey[len("watch.mr.") :]
        if not val or mid in seen:
            continue
        proj, _, iid = mid.rpartition("!")
        try:
            state = (gl.mr_state(proj, int(iid)) or {}).get("state", "")
        except Exception:  # noqa: BLE001
            continue
        if state not in ("merged", "closed"):
            continue
        unit = (_get(ctx, skey) or {}).get("unit") or f"mr:{mid}"
        text = f"{mid.rsplit('/', 1)[-1]}: {'влит' if state == 'merged' else 'закрыт без мержа'}"
        payload = {"mr": {"id": mid, "project": proj}}
        out.append(Event("MR", unit, f"mr.{state}", f"mr.{state}:{mid}", payload, text, clears=skey))
    return out


def _mr(m: dict) -> dict:
    return {
        k: m[k] for k in ("id", "project", "branch", "target", "title", "web_url", "mine", "sha", "author") if k in m
    }


# --- MR, где я ревьюер ---------------------------------------------------------------------------------------------
def _watch_review(ctx, gl) -> int:
    """MR, где я ревьюер, — одним списочным запросом (sha, число реплик): новый head / реплика → mr.review
    (mr-review берёт только эти MR, а не всю очередь)."""
    if not gl.live:
        return 0
    rows = (
        gl.cli.json("GET", f"/api/v4/merge_requests?reviewer_username={gl.me()}&state=opened&scope=all&per_page=100")
        or []
    )
    n = 0
    for r in rows:
        mid = (r.get("references") or {}).get("full", "")
        if not mid:
            continue
        key = f"watch.rv.{mid}"
        old = _get(ctx, key)
        now = {"sha": r.get("sha", ""), "notes": int(r.get("user_notes_count") or 0)}
        if old is not None and (now["sha"] != old.get("sha") or now["notes"] > int(old.get("notes") or 0)):
            what = "новый head" if now["sha"] != old.get("sha") else "новая реплика"
            mr = {"id": mid, "mine": False, "web_url": r.get("web_url", "")}
            text = f"{mid.rsplit('/', 1)[-1]} (ревью): {what}"
            dedup = f"mr.review:{mid}:{now['sha']}:{now['notes']}"
            ev = Event("MR", f"mr:{mid}", "mr.review", dedup, {"mr": mr}, text, mr["web_url"])
            n += _emit(ctx, [ev])
        _put(ctx, key, now)
    return n


# --- мои тикеты --------------------------------------------------------------------------------------------------
def _watch_tickets(ctx, tickets: list[dict]) -> int:
    first = ctx.ledger.get_state("watch.started.ticket", None) is None
    n, seen = 0, set()
    for t in tickets:
        key = t.get("key") or t.get("id")
        if not key:
            continue
        seen.add(key)
        skey = f"watch.ticket.{key}"
        old = _get(ctx, skey)
        now = {"status": t.get("status", ""), "title": t.get("summary", ""), "updated": t.get("updated", "")}
        now["seq"] = (old or {}).get("seq", 0) + int(old is not None and now["status"] != old.get("status"))
        if old is None:
            text = f"новая задача на мне: «{now['title'][:60]}» [{now['status']}]"
            evs = [] if first else [_ticket_event(key, "ticket.new", f"ticket.new:{key}:{_stamp()}", text)]
        else:
            evs = _ticket_events(key, old, now)
        n += _emit(ctx, evs)
        _put(ctx, skey, now)
    if tickets:  # пустой ответ — не «всё ушло»
        n += _emit(ctx, _gone_tickets(ctx, seen))
    if first and not ctx.dry_run:
        ctx.ledger.set_state("watch.started.ticket", "1")
    return n


def _ticket_events(key: str, old: dict, now: dict) -> list[Event]:
    """Правка тикета (комментарий, поля — jira-comments посмотрит только его) или смена статуса."""
    status, was = now["status"], old.get("status", "")
    out = []
    if (
        now["updated"]
        and old.get("updated")
        and now["updated"] != old.get("updated")
        and not (status and status != was)
    ):
        out.append(_ticket_event(key, "ticket.updated", f"ticket.updated:{key}:{now['updated']}", "тикет обновлён"))
    if status and status != was:
        key2, text = f"ticket.status:{key}:{status}:{now['seq']}", f"статус {was or '—'} → {status}"
        out.append(_ticket_event(key, "ticket.status", key2, text, status=status, was=was))
    return out


def _ticket_event(key: str, kind: str, dedup: str, text: str, clears: str = "", **extra) -> Event:
    return Event("Jira", key, kind, dedup, {"ticket": key, **extra}, text, clears=clears)


def _gone_tickets(ctx, seen: set[str]) -> list[Event]:
    out = []
    for skey, val in ctx.ledger.states("watch.ticket.").items():
        key = skey[len("watch.ticket.") :]
        if val and key not in seen:
            text = "задача закрыта или снята с меня"
            out.append(_ticket_event(key, "ticket.gone", f"ticket.gone:{key}:{_stamp()}", text, clears=skey))
    return out


# --- общее -------------------------------------------------------------------------------------------------------
def _emit(ctx, evs: list[Event]) -> int:
    """События → ledger (дедуп по ключу) → сколько встало новых. Снимок clears снимается только после записи."""
    n = 0
    for e in evs:
        n += bool(events.emit(ctx, e.source, e.unit, e.kind, e.key, e.payload, e.text, e.link))
        if e.clears:
            _put(ctx, e.clears, None)
    return n


def _stamp() -> str:
    """Метка времени в ключ события, которое может повториться (тикет снова на мне / снова снят)."""
    return str(int(time.time()))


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
