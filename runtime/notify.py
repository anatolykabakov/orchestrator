"""Отчёты прогона по уровням: лог / тред единицы работы / канал.

21.11: в канал оркестратора за 48 ч ушло ~150 строк, внимания из них требовали ~20%: «нажал build», ребейзы,
подъём пинов, «апрув», «ждём» вперемешку с ❗. Теперь:
- лог — рутина без решения (уже есть в журнале демона и карточке единицы): в канал не идёт;
- тред — всё по тикету/MR: один тред на единицу работы (корневой пост «🧵 ADAS-N»), строки — ответами;
- канал — то, что ждёт человека (❗, ✅ можно вливать/закрыть, сеть, тесты): корневой строкой со ссылкой на тред.
Однотипные ❗ (треды «решаешь ты» по одному MR) склеиваются; одна и та же ❗/✅ по единице за сутки в канал
второй раз не идёт — только в тред. Правила дополняются в settings `notify.log_patterns` / `notify.channel_patterns`.
"""

from __future__ import annotations

import hashlib
import re
import time

# рутина: сделано само, решения не требует
LOG_PATTERNS = [
    r"^нажал «",
    r"^ребейз",
    r"^слил: merge \S+: конфликтов в коде нет",
    r"^lint-fix",
    r"^падает у всех",
    r"^[\w/.+-]+ \S+ → \S+ \(.*\), push",  # подъём пина/сабмодуля с push
    r"^ревью: (апрув|замечаний нет|закрыл тредов)",
    r"^смержено \d+ из \d+, ждём",
    r"^⏳",  # напоминания open-items — в статусе «Мои задачи»
]
# ждёт человека
CHANNEL_PATTERNS = [r"❗", r"^✅", r"закрыть\?"]
CHANNEL_JOBS = {"netcheck", "selfcheck"}
REPEAT_S = 24 * 3600

_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_AUTONOMY = re.compile(r"^❗ к тебе: (\[тред\]\([^)]+\)) — по рамкам автономии решаешь ты \((\w+)\)")


def level(job: str, text: str, settings=None) -> str:
    get = (lambda k: (settings.get(k, []) or [])) if settings is not None else (lambda k: [])
    if job in CHANNEL_JOBS or any(re.search(p, text) for p in CHANNEL_PATTERNS + get("notify.channel_patterns")):
        return "channel"
    if any(re.search(p, text) for p in LOG_PATTERNS + get("notify.log_patterns")):
        return "log"
    return "thread"


def signature(unit: str, text: str) -> str:
    """Смысл строки без ссылок, чисел и имён бэгов: «✅ гейт чистый» по разным заездам — одна подпись."""
    t = _LINK.sub(r"\1", text)
    t = re.sub(r"BAG_[\d_]+|[0-9a-f]{7,40}|\d+", "N", t)
    return hashlib.sha1(f"{unit}|{t[:160]}".encode()).hexdigest()[:16]


def merge_autonomy(items: list[dict]) -> list[dict]:
    """«❗ решаешь ты (fix_my_mr)» по треду — одна строка на MR со ссылками на все треды."""
    out, groups = [], {}
    for it in items:
        m = _AUTONOMY.match(it["text"])
        if not m:
            out.append(it)
            continue
        key = (it["ref"], m.group(2))
        if key in groups:
            groups[key]["links"].append(m.group(1))
        else:
            groups[key] = {**it, "links": [m.group(1)], "why": m.group(2)}
            out.append(groups[key])
    for g in groups.values():
        if len(g["links"]) > 1:
            g["text"] = f"❗ к тебе: {len(g['links'])} тредов ждут твоего решения ({g['why']}): " + ", ".join(
                g["links"]
            )
    return out


def _line(it: dict) -> str:
    return f"{it['ref']} — {it['text']}" if it["ref"] else it["text"]


def _thread_root(ctx, mm, target: str, unit: str, ref: str) -> str:
    key = f"notify.thread.{unit}"
    root = ctx.ledger.get_state(key, "") or ""
    if not root:
        if re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", unit):  # тикет — по нему, а не по первому попавшемуся MR
            base = str(ctx.settings.get("jira.url", "https://jira.e-kama.com")).rstrip("/")
            ref = f"[{unit}]({base}/browse/{unit})"
        root = mm.post_thread(target, f"🧵 **{ref or unit}** — журнал работы") or ""
        if root:
            ctx.ledger.set_state(key, root)
    return root


def deliver(ctx, job: str, items: list[dict], mm, target: str, chunks) -> None:
    """items — ctx.report_items прогона. Сбой доставки — исключение (once не помечаются, runner)."""
    head = f"**{job}**"
    now = time.time()
    by_unit: dict[str, list[dict]] = {}
    chan: list[dict] = []
    for it in merge_autonomy(items):
        lv = level(job, it["text"], ctx.settings)
        if lv == "log":
            ctx.log.info(f"notify[лог] {_line(it)}")
            continue
        unit = it.get("unit") or ""
        if unit:
            by_unit.setdefault(unit, []).append(it)
        if lv == "channel" or not unit:
            if unit:
                sk = f"notify.sig.{signature(unit, it['text'])}"
                last = float(ctx.ledger.get_state(sk, "0") or 0)
                if now - last < REPEAT_S:
                    continue  # то же самое по этой единице за сутки уже было в канале — только в тред
                it["_sig"] = sk
            chan.append(it)
    roots = {}
    for unit, its in by_unit.items():
        root = _thread_root(ctx, mm, target, unit, its[0]["ref"])
        if not root:
            continue
        roots[unit] = root
        for msg in chunks(head, [f"• {it['text']}" for it in its]):
            mm.post_thread(target, msg, root)
    if chan:
        link = getattr(mm, "permalink", None)
        lines = []
        for it in chan:
            tail = f" · [тред]({link(roots[it['unit']])})" if link and it.get("unit") in roots else ""
            lines.append(f"• {_line(it)}{tail}")
        for msg in chunks(head, lines):
            mm.post(target, msg)
    for it in chan:
        if it.get("_sig"):
            ctx.ledger.set_state(it["_sig"], str(now))
