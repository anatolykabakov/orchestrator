"""Единица работы — тикет «ADAS-N» или MR без тикета «mr:<group/proj!N>»: всё её состояние в одном месте.

Единственный модуль, который знает, где в ledger лежит состояние работы. Остальные — через get / put / scan и
функции ниже (раньше каждая джоба читала и писала свои ключи, и картины расходились: ADAS-54609 «нет выводов
анализа» и «MR влиты — в Done» одновременно).

Поля (хранилище — state ledger, формат прежний):
- plan — план задачи демона (task.<u>.plan); context — чекпоинт контекста сессии (task.<u>.context, строка);
- wait — чего ждём: {mrs, needs, since} (task.<u>.wait); mrs — кэш MR тикета {at, mrs} (ticket_mrs.<u>);
- review — ревью задачи (task_review.<u>); analysis — проверка выводов анализа (analysis_review.<u>);
- close — шаги до закрытия (close.<u>); close_model — кеш хода модели для них (close.<u>.model);
- events — журнал карточки: [{at, src, text, link}] (card.<u>.events);
- open — открытые пункты работы: {items: [{id, kind, ref, what, owner, since, closed_at, …}]} (agents/open_items).
Треды MM (mm.thread.* / mm.follow.*) — не поля единицы, а привязки треда к ней: threads() их собирает.

Карточка = load(): долгая память, которую пишет код, а не модель (сессия на qwen короткая, сжатие теряет детали).
Годится и демону (Ledger), и MCP (только чтение: get_state / states / _q).
"""

from __future__ import annotations

import json
import re
import time

MAX_EVENTS = 30

_KEYS = {
    "plan": "task.{u}.plan",
    "context": "task.{u}.context",
    "wait": "task.{u}.wait",
    "review": "task_review.{u}",
    "analysis": "analysis_review.{u}",
    "mrs": "ticket_mrs.{u}",
    "close": "close.{u}",
    "close_model": "close.{u}.model",
    "events": "card.{u}.events",
    "prereqs": "task.{u}.prereqs",  # прежние пререквизиты — переносятся в open (agents/open_items.select)
    "open": "task.{u}.open",
    "aw": "aw.{u}",  # AW-миграция: нода, эпик, вердикт гейта ADAS-52330 (agents/chat/aw, agents/open_items)
    "ride": "ride.{u}",  # накат: want (катать в ближайший накат), mr, desc, owner, done — версии (agents/ride/ride_bot)
    "ride_checklist": "ride.{u}.checklist",  # чек-лист заезда (agents/ride/ride_checklist)
    "ride_result": "ride.{u}.result",  # разбор бэга по чек-листу
    "ride_review": "ride.{u}.review",  # разбор бегов наката по задаче: {бег: вердикт, замечания} (agents/ride/ride_review)
    "bag_gate": "ride.{u}.bags",  # проверка на свежих бегах до наката (agents/ride/bag_gate)
    "handoff": "session.{u}.handoff",  # передача дел при ротации сессии: {text, from, at} (agents/taskctx.rotate)
    "infra": "task.{u}.infra",  # последний сбой инфраструктуры (lock, песочница): {why, at} — попытка не засчитана
}
_TEXT = {"context"}
_LIST = {"events"}


# --- имена ---------------------------------------------------------------------------------------------------
def unit(mr: dict | None = None, ticket: str = "") -> str:
    """Единица работы: тикет; MR — тикет из ветки/заголовка, иначе «mr:<id>»."""
    if ticket:
        return ticket
    if mr:
        m = re.search(r"\b[A-Z][A-Z0-9]+-\d+\b", f"{mr.get('branch', '')} {mr.get('title', '')}")
        return m.group(0) if m else f"mr:{mr['id']}"
    return ""


def unit_of_key(key: str) -> str:
    """Ключ каталога сессий (task:ADAS-N / mr:<id> / thread:<root>) → единица работы ('' — тред без работы)."""
    if key.startswith("task:"):
        return key[5:]
    return key if key.startswith("mr:") else ""


def _store(u: str) -> str:
    """Имя единицы в ключах ledger: MR без тикета — как суффикс его сессии (mr-<slug>), иначе — как есть."""
    return "mr-" + re.sub(r"[^\w.-]+", "-", u[3:]) if u.startswith("mr:") else u


def key_of(u: str, field: str) -> str:
    return _KEYS[field].format(u=_store(u))


# --- чтение / запись -----------------------------------------------------------------------------------------
def get(led, u: str, field: str):
    """Поле единицы: dict (по умолчанию {}), list для events, str для context."""
    raw = led.get_state(key_of(u, field), "") or ""
    if field in _TEXT:
        return raw
    try:
        v = json.loads(raw or "null")
    except (ValueError, TypeError):
        v = None
    if field in _LIST:
        return v if isinstance(v, list) else []
    return v if isinstance(v, dict) else {}


def put(led, u: str, field: str, value, *, dry: bool = False) -> None:
    """Записать поле (dry — не пишем). Пустое значение — стереть."""
    if dry or not u:
        return
    if field in _TEXT:
        val = str(value or "")
    else:
        val = json.dumps(value, ensure_ascii=False) if value else ""
    led.set_state(key_of(u, field), val)


def scan(led, field: str) -> dict[str, object]:
    """Все единицы с непустым полем → {единица: значение} (ожидания мержа, шаги до закрытия)."""
    pat = _KEYS[field]
    head, tail = pat.split("{u}")
    out = {}
    for k, raw in led.states(head).items():
        if not raw or not k.endswith(tail):
            continue
        name = k[len(head) : len(k) - len(tail)] if tail else k[len(head) :]
        if "." in name:  # close.<u>.model при поиске close.<u>
            continue
        try:
            out[name] = raw if field in _TEXT else json.loads(raw)
        except (ValueError, TypeError):
            continue
    return out


def known(led) -> list[str]:
    """Тикеты, о которых демон что-то знает (план, ревью, анализ, кэш MR)."""
    keys = set()
    for field in ("plan", "review", "analysis", "mrs"):
        keys |= {k for k in scan(led, field) if re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", k)}
    return sorted(keys)


# --- журнал карточки -----------------------------------------------------------------------------------------
def event(led, u: str, source: str, text: str, link: str = "", *, dry: bool = False) -> None:
    """Событие в журнал единицы (новыми в конце, не больше MAX_EVENTS)."""
    if dry or not u or not text:
        return
    ev = get(led, u, "events")
    ev.append({"at": time.time(), "src": source, "text": " ".join(text.split())[:300], "link": link})
    put(led, u, "events", ev[-MAX_EVENTS:])


def events(led, u: str, n: int = 5) -> list[dict]:
    return get(led, u, "events")[-n:]


def context(led, u: str) -> str:
    return " ".join((get(led, u, "context") or "").split())


def wait(led, u: str) -> str:
    return str(get(led, u, "wait").get("needs") or "")


def _threads(led, u: str) -> list[str]:
    """Треды MM работы: привязанные чатом (mm.thread.<root>.session) и отслеживаемые (mm.follow.<root>.unit)."""
    keys = {u} if u.startswith("mr:") else {f"task:{u}", u}
    out = []
    for prefix, field in (("mm.thread.", "session"), ("mm.follow.", "unit")):
        for skey, val in led.states(prefix).items():
            try:
                d = json.loads(val or "{}") or {}
            except (ValueError, TypeError):
                continue
            root = skey[len(prefix) :]
            if d.get(field) in keys and root not in out:
                out.append(root)
    return out


# --- состояние целиком и решения по нему ---------------------------------------------------------------------
def load(led, u: str, threads: bool = False) -> dict:
    """Состояние единицы работы (карточка). threads=True — ещё треды MM (перебор всех привязок: только где нужны)."""
    is_ticket = not u.startswith("mr:")
    plan = get(led, u, "plan") if is_ticket else {}
    review = get(led, u, "review") if is_ticket else {}
    analysis = get(led, u, "analysis") if is_ticket else {}
    mrs = (get(led, u, "mrs").get("mrs") or []) if is_ticket else []
    is_analysis = plan.get("type") == "analysis" or review.get("code_task") is False or bool(analysis)
    expected = sorted({s["repo"] for s in plan.get("steps") or [] if s.get("repo")}) if not is_analysis else []
    merged = {m.get("project") for m in mrs if m.get("state") == "merged"}
    return {
        "key": u,
        "ticket": u if is_ticket else "",
        "plan": plan,
        "context": context(led, u),
        "wait": wait(led, u),
        "review": review,
        "analysis": analysis,
        "mrs": mrs,
        "open_mrs": [m for m in mrs if m.get("state") == "opened"],
        "merged_mrs": [m for m in mrs if m.get("state") == "merged"],
        "closed_mrs": [m for m in mrs if m.get("state") == "closed"],
        "is_analysis": is_analysis,
        "expected_repos": expected,
        "merged_repos": sorted(r for r in expected if r in merged),
        "close": get(led, u, "close"),
        "events": events(led, u, 8),
        "threads": _threads(led, u) if threads else [],
        "session": (led.get_state(f"opencode.session.{_store(u)}", "") or ""),
    }


def analysis_open(c: dict) -> bool:
    """Задача на анализ, выводы которой не полные — закрывают выводы, а не MR."""
    return c["is_analysis"] and not (c["analysis"].get("complete") and not c["analysis"].get("missing"))


def can_close_by_mrs(c: dict) -> bool:
    """Все MR влиты, ничего не ждём, пробелов ревью нет и это не незакрытый анализ — тикет можно в Done."""
    return (
        bool(c["merged_mrs"])
        and not c["open_mrs"]
        and not c["wait"]
        and not c["review"].get("gaps")
        and not analysis_open(c)
    )


def pipeline(c: dict) -> str:
    """Где задача в конвейере одной строкой: MR k из n по плану, ревью задачи, выводы анализа."""
    parts = []
    if c["expected_repos"]:
        parts.append(f"MR смержено {len(c['merged_repos'])} из {len(c['expected_repos'])}")
    elif c["mrs"]:  # 04.12 ADAS-55514: у задачи-анализа MR не считались — в списке «backlog, работа не велась»
        parts.append(f"MR влито {len(c['merged_mrs'])} из {len(c['mrs'])}")
    elif c["plan"]:
        parts.append(f"план демона ({c['plan'].get('type') or '?'}), MR нет")
    rv, ar = c["review"], c["analysis"]
    if rv.get("code_task") is False:
        parts.append("задача на анализ")
    elif rv:
        parts.append("ревью задачи: чисто" if rv.get("done") else f"ревью задачи: пробелов {len(rv.get('gaps') or [])}")
    if ar:
        parts.append("выводы полные" if ar.get("complete") else f"нет вывода по {len(ar.get('missing') or [])} п.")
        if ar.get("contradictions"):
            parts.append(f"❗ противоречий в выводах {len(ar['contradictions'])}")
        if ar.get("corrections"):
            parts.append(f"поздние поправки выводов {len(ar['corrections'])}")
    return "; ".join(parts)


def when(ts) -> str:
    """Время для людей «ДД.ММ ЧЧ:ММ» (местное); пусто/битое — «?». Одно на весь код (было 4 копии)."""
    try:
        return time.strftime("%d.%m %H:%M", time.localtime(float(ts))) if ts else "?"
    except (TypeError, ValueError, OverflowError):
        return "?"


_when = when


def hint(led, u: str) -> str:
    """Строка «о чём сейчас» для каталога сессий: контекст, ждём, последнее событие."""
    parts = []
    c = context(led, u)
    if c:
        parts.append(c[:120])
    w = wait(led, u)
    if w:
        parts.append(f"ждём: {w[:80]}")
    ev = events(led, u, 1)
    if ev:
        parts.append(f"{_when(ev[-1]['at'])} {ev[-1]['src']}: {ev[-1]['text'][:80]}")
    return "; ".join(parts)


def render(led, u: str, permalink=None) -> list[str]:
    """Строки карточки для orc_status: контекст, ждём, события, треды."""
    out = []
    c = context(led, u)
    if c:
        out.append(f"контекст: {c[:400]}")
    opened = [x for x in get(led, u, "open").get("items") or [] if not x.get("closed_at") and x.get("kind") != "step"]
    if opened:
        out.append("открыто:")
        out += [
            f"  [{x['owner']}] {x['what'][:160]} — {int((time.time() - x['since']) // 86400)} дн."
            + (f" (от {x['who']})" if x.get("who") else "")
            for x in opened
        ]
    elif wait(led, u):
        out.append(f"ждём: {wait(led, u)[:200]}")
    ev = events(led, u, 8)
    if ev:
        out.append("события:")
        out += [
            f"  {_when(e['at'])} {e['src']}: {e['text'][:200]}" + (f" ({e['link']})" if e.get("link") else "")
            for e in ev
        ]
    th = _threads(led, u)
    if th:
        out.append("треды MM: " + ", ".join(permalink(r) if permalink else r for r in th[:8]))
    return out


threads = _threads  # публичное имя (orc_status, карточка)
