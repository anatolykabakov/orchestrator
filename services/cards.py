"""Карточка единицы работы — долгая память по тикету / MR, которую пишет код, а не модель (docs/assistant_plan.md, этап 1).

Сессия opencode — рабочая память для рассуждений (на qwen короткая, сжатие теряет детали). Карточка — то, что
должно пережить сессию: контекст задачи (task.<KEY>.context), чего ждём (task.<KEY>.wait), журнал событий
(card.<unit>.events — треды MM, упоминания, правки по просьбам), треды MM, привязанные к работе. Ход начинается
с карточки и дельты; каталог сессий и orc_status показывают её строкой без хода модели.

Только ledger (get_state / set_state / states / _q) — годится и демону (Ledger), и MCP (только чтение).
Единица работы: тикет «ADAS-N»; MR без тикета — «mr:<group/proj!N>».
"""

from __future__ import annotations

import json
import re
import time

MAX_EVENTS = 30


def unit(mr: dict | None = None, ticket: str = "") -> str:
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
    if key.startswith("mr:"):
        return key
    return ""


def _json(led, key: str, default):
    try:
        return json.loads(led.get_state(key, "") or "null") or default
    except (ValueError, TypeError):
        return default


def event(led, unit_: str, source: str, text: str, link: str = "", *, dry: bool = False) -> None:
    """Событие в журнал единицы работы (новыми в конце, не больше MAX_EVENTS)."""
    if dry or not unit_ or not text:
        return
    key = f"card.{unit_}.events"
    ev = _json(led, key, [])
    ev.append({"at": time.time(), "src": source, "text": " ".join(text.split())[:300], "link": link})
    led.set_state(key, json.dumps(ev[-MAX_EVENTS:], ensure_ascii=False))


def events(led, unit_: str, n: int = 5) -> list[dict]:
    return _json(led, f"card.{unit_}.events", [])[-n:]


def threads(led, unit_: str) -> list[str]:
    """Треды MM работы: привязанные чатом (mm.thread.<root>.session) и отслеживаемые (mm.follow.<root>.unit)."""
    keys = {f"task:{unit_}", unit_} if not unit_.startswith("mr:") else {unit_}
    out = []
    for skey, val in led.states("mm.thread.").items() if hasattr(led, "states") else []:
        d = _jsonv(val)
        if d.get("session") in keys:
            out.append(skey[len("mm.thread."):])
    for skey, val in led.states("mm.follow.").items() if hasattr(led, "states") else []:
        if _jsonv(val).get("unit") == unit_:
            root = skey[len("mm.follow."):]
            if root not in out:
                out.append(root)
    return out


def _jsonv(val) -> dict:
    try:
        return json.loads(val or "{}") or {}
    except (ValueError, TypeError):
        return {}


def context(led, unit_: str) -> str:
    return " ".join((led.get_state(f"task.{unit_}.context", "") or "").split())


def wait(led, unit_: str) -> str:
    return str(_json(led, f"task.{unit_}.wait", {}).get("needs") or "")


def _when(ts) -> str:
    try:
        return time.strftime("%d.%m %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError):
        return "?"


def hint(led, unit_: str) -> str:
    """Строка «о чём сейчас» для каталога сессий: контекст, ждём, последнее событие."""
    parts = []
    c = context(led, unit_)
    if c:
        parts.append(c[:120])
    w = wait(led, unit_)
    if w:
        parts.append(f"ждём: {w[:80]}")
    ev = events(led, unit_, 1)
    if ev:
        parts.append(f"{_when(ev[-1]['at'])} {ev[-1]['src']}: {ev[-1]['text'][:80]}")
    return "; ".join(parts)


def render(led, unit_: str, permalink=None) -> list[str]:
    """Строки карточки для orc_status (дополняют план/MR/ревью, которые там уже есть)."""
    out = []
    c = context(led, unit_)
    if c:
        out.append(f"контекст: {c[:400]}")
    w = wait(led, unit_)
    if w:
        out.append(f"ждём: {w[:200]}")
    ev = events(led, unit_, 8)
    if ev:
        out.append("события:")
        out += [f"  {_when(e['at'])} {e['src']}: {e['text'][:200]}" + (f" ({e['link']})" if e.get("link") else "")
                for e in ev]
    th = threads(led, unit_)
    if th:
        out.append("треды MM: " + ", ".join(permalink(r) if permalink else r for r in th[:8]))
    return out
