"""Отчёты прогона по уровням: лог / тред единицы работы / канал.

21.11: в канал оркестратора за 48 ч ушло ~150 строк, внимания из них требовали ~20%: «нажал build», ребейзы,
подъём пинов, «апрув», «ждём» вперемешку с ❗. Теперь:
- лог — рутина без решения (уже есть в журнале демона и карточке единицы): в канал не идёт;
- тред — всё по тикету/MR: один тред на единицу работы (корневой пост «🧵 ADAS-N»), строки — ответами;
- канал — то, что ждёт человека (❗, ✅ можно вливать/закрыть, сеть, тесты): корневой строкой со ссылкой на тред.
21.11 (вторая итерация): всё по единице работы — только в её тред, без дублей в канал; вопрос ко мне — пометкой
в корневом посте треда. Однотипные ❗ (треды «решаешь ты» по одному MR) склеиваются; одна и та же ❗/✅ по
единице за сутки второй раз не пишется. Правила дополняются в settings `notify.log_patterns` / `notify.channel_patterns`.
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


_TICKET = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")
_MR = re.compile(r"\b((?:[\w.-]+/)+[\w.-]+)!(\d+)\b")
_MM = re.compile(r"/pl/([a-z0-9]{26})\b")


def infer_unit(ref: str, text: str) -> str:
    """Строка без единицы (work#77, «просьба», «inbox»…) — единица из текста: тикет → MR → тред MM ('' — нет)."""
    blob = f"{ref} {text}"
    tickets = set(_TICKET.findall(blob))
    if len(tickets) > 1:
        return ""  # про несколько работ сразу (накат: «какую катать?») — общее, в канал
    if tickets:
        return tickets.pop()
    if m := _MR.search(blob):
        return f"mr:{m.group(1)}!{m.group(2)}"
    if m := _MM.search(blob):
        return f"mm:{m.group(1)}"
    return ""


def _title(ctx, mm, unit: str, ref: str) -> str:
    if re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", unit):  # тикет — по нему, а не по первому попавшемуся MR
        base = str(ctx.settings.get("jira.url", "https://jira.e-kama.com")).rstrip("/")
        return f"[{unit}]({base}/browse/{unit})"
    if unit.startswith("mm:") and hasattr(mm, "permalink"):
        return f"[тред MM]({mm.permalink(unit[3:])})"
    return ref or unit


def _thread_root(ctx, mm, target: str, unit: str, ref: str) -> str:
    key = f"notify.thread.{unit}"
    root = ctx.ledger.get_state(key, "") or ""
    if not root:
        title = f"🧵 **{_title(ctx, mm, unit, ref)}** — журнал работы"
        root = mm.post_thread(target, title) or ""
        if root:
            ctx.ledger.set_state(key, root)
            ctx.ledger.set_state(f"notify.title.{unit}", title)
    return root


def _flag_root(ctx, mm, unit: str, root: str, text: str) -> None:
    """Вопрос ко мне в треде — пометка в корневом посте (правка, канал не засоряется): видно в списке тредов."""
    if not hasattr(mm, "update_post"):
        return
    title = ctx.ledger.get_state(f"notify.title.{unit}", "") or f"🧵 **{unit}** — журнал работы"
    short = _LINK.sub(r"\1", text).removeprefix("❗ к тебе:").strip()[:140]
    try:
        mm.update_post(root, f"{title}\n❗ ждёт тебя ({time.strftime('%d.%m %H:%M')}): {short}")
    except Exception:  # noqa: BLE001 — пометка вторична
        pass


def deliver(ctx, job: str, items: list[dict], mm, target: str, chunks) -> None:
    """items — ctx.report_items прогона. Всё по единице работы (тикет, MR, тред MM) — только в её тред; в канал —
    только строки без единицы (сеть, тесты демона, накат). ❗ по единице — ещё пометкой в корне треда.
    Одна и та же ❗/✅ по единице за сутки второй раз не пишется. Сбой доставки — исключение (runner)."""
    head = f"**{job}**"
    now = time.time()
    by_unit: dict[str, list[dict]] = {}
    chan: list[dict] = []
    for it in merge_autonomy(items):
        lv = level(job, it["text"], ctx.settings)
        if lv == "log":
            ctx.log.info(f"notify[лог] {_line(it)}")
            continue
        unit = it.get("unit") or infer_unit(it["ref"], it["text"])
        if not unit:
            chan.append(it)
            continue
        if lv == "channel":
            sk = f"notify.sig.{signature(unit, it['text'])}"
            if now - float(ctx.ledger.get_state(sk, "0") or 0) < REPEAT_S:
                ctx.log.info(f"notify[повтор] {_line(it)}")
                continue
            ctx.ledger.set_state(sk, str(now))
            it["_flag"] = "❗" in it["text"]
        by_unit.setdefault(unit, []).append(it)
    for unit, its in by_unit.items():
        root = _thread_root(ctx, mm, target, unit, its[0]["ref"])
        if not root:
            chan.extend(its)  # тред не создался — не теряем
            continue
        for msg in chunks(head, [f"• {it['text']}" for it in its]):
            mm.post_thread(target, msg, root)
        flagged = [it for it in its if it.get("_flag")]
        if flagged:
            _flag_root(ctx, mm, unit, root, flagged[-1]["text"])
    if chan:
        for msg in chunks(head, [f"• {_line(it)}" for it in chan]):
            mm.post(target, msg)
