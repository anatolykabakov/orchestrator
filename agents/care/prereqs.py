"""Пререквизиты задач — чего задача ждёт, чтобы двигаться дальше, и как это проверить (docs/assistant_plan.md).

Большая часть рутины и то, что теряется: задача зависает на выпуске пина, неотвеченном комментарии, просьбе заезда,
отсутствии ревьюера — и никто не вспоминает. Теперь у задачи — список пререквизитов (поле prereqs единицы работы):
{id, type, ref, what, who, since, done_at, note, nudged}. Типы и проверка (раз в 30 мин, джоба prereqs):
- merge — MR влит (mr_state);
- release — пакет из MR выпущен: MR влит и у merge-коммита есть тег (tags_containing);
- package — поднят пин пакета в MR задачи (событие mr.bump — care/watch);
- review — у MR есть ревьюер; approval — MR набрал апрувы (mr_signals);
- ride — фикс задачи доехал до сборки заезда (facts.where_fix: ветки temp/da_*, test/*);
- answer — человек ответил в тикете после вопроса (comments_full);
- manual — проверяется командой (@qwen «дождались …», действие unwait) или сменой статуса тикета.
Откуда берутся: needs плана задачи (MR, «релиз», «заезд», «ответ …», имена пакетов), команда @qwen (действие wait).
Выполнено — событие в журнал работы; все закрыты — продолжение задачи в очередь.
Висит дольше prereqs.nudge_days — шаг «напомнить» в «до закрытия» (дайджест) и один раз «❗ к тебе».
"""

from __future__ import annotations

import hashlib
import re
import time

from ...core import ForEach, Produce, registry
from ...services import units

TYPES = ("merge", "release", "package", "review", "approval", "ride", "answer", "manual")
_MR = re.compile(r"\b([\w.-]+(?:/[\w.-]+)+)!(\d+)\b")
_RELEASE = re.compile(r"релиз|выпуск|выпустить|тег|зарелиж|опубликов", re.I)
_RIDE = re.compile(r"заезд|проезд|на машине|эксперимент|бэг|ездящ", re.I)
_ANSWER = re.compile(r"ответ[аи]?\b|уточнить у|спросить у|подтвержд", re.I)
RESUME_KIND = "task.resume"


# --- хранение ------------------------------------------------------------------------------------------------
def items(led, unit: str) -> list[dict]:
    return list(units.get(led, unit, "prereqs").get("items") or [])


def open_items(led, unit: str) -> list[dict]:
    return [p for p in items(led, unit) if not p.get("done_at")]


def _save(ctx, unit: str, rows: list[dict]) -> None:
    units.put(ctx.ledger, unit, "prereqs", {"items": rows[-40:]} if rows else None, dry=ctx.dry_run)


def add(ctx, unit: str, type_: str, ref: str, what: str, who: str = "", source: str = "") -> dict | None:
    """Новый пререквизит (тот же тип+ref открытый — не дублируем). → запись или None."""
    if not unit or type_ not in TYPES:
        return None
    rows = items(ctx.ledger, unit)
    if any(p["type"] == type_ and p["ref"] == ref and not p.get("done_at") for p in rows):
        return None
    pid = hashlib.sha1(f"{unit}|{type_}|{ref}|{what}".encode()).hexdigest()[:8]
    row = {
        "id": pid,
        "type": type_,
        "ref": ref,
        "what": " ".join(what.split())[:200],
        "who": who,
        "since": time.time(),
        "source": source,
    }
    _save(ctx, unit, rows + [row])
    units.event(ctx.ledger, unit, "ждём", row["what"], dry=ctx.dry_run)
    return row


def close(ctx, unit: str, pid: str, note: str) -> dict | None:
    rows = items(ctx.ledger, unit)
    hit = next((p for p in rows if p["id"] == pid and not p.get("done_at")), None)
    if not hit:
        return None
    hit.update(done_at=time.time(), note=note[:200])
    _save(ctx, unit, rows)
    units.event(ctx.ledger, unit, "дождались", f"{hit['what']} — {note}"[:280], dry=ctx.dry_run)
    return hit


# --- откуда берутся ------------------------------------------------------------------------------------------
def from_needs(ctx, unit: str, needs: str, source: str = "plan") -> list[dict]:
    """needs плана задачи / текст команды → пререквизиты по признакам: MR (влит / выпущен), пакет, заезд, ответ.
    Ничего не распознано, но текст есть — manual (проверка командой или сменой статуса тикета)."""
    from ...services.facts import packages

    text = " ".join((needs or "").split())
    if not text:
        return []
    out = []
    release = bool(_RELEASE.search(text))
    for proj, iid in dict.fromkeys(_MR.findall(text)):
        ref = f"{proj}!{iid}"
        out.append(
            add(
                ctx,
                unit,
                "release" if release else "merge",
                ref,
                f"{'выпуск пакета из' if release else 'мерж'} {ref}",
                source=source,
            )
        )
    for name in packages():
        if re.search(rf"\b{re.escape(name)}\b", text, re.I) and not any(r and r["type"] == "release" for r in out):
            out.append(add(ctx, unit, "package", name, f"пин {name} в MR задачи", source=source))
    if _RIDE.search(text):
        out.append(add(ctx, unit, "ride", unit, f"заезд со сборкой, где есть фикс {unit}", source=source))
    m = _ANSWER.search(text)
    if m:
        who = (
            re.search(r"(?:у|от)\s+([A-ZА-Я][\w.]+(?:\s[A-ZА-Я][\w.]+)?|[a-z]+\.[a-z]+)", text[m.start() :])
            or [None, ""]
        )[1]
        out.append(add(ctx, unit, "answer", unit, f"ответ {who or 'в тикете'}: {text[:120]}", who=who, source=source))
    if not any(out):
        out.append(add(ctx, unit, "manual", hashlib.sha1(text.encode()).hexdigest()[:8], text[:200], source=source))
    return [r for r in out if r]


# --- проверка ------------------------------------------------------------------------------------------------
def _mr(gl, ref: str) -> tuple[str, int]:
    proj, _, iid = ref.rpartition("!")
    return proj, int(iid)


def check_one(ctx, unit: str, p: dict) -> str:
    """Выполнено → короткая заметка; не выполнено / не проверить — ''."""
    gl, jira = ctx.services.gitlab, ctx.services.jira
    t, ref = p["type"], p["ref"]
    try:
        if t in ("merge", "release"):
            st = gl.mr_state(*_mr(gl, ref)) or {}
            if st.get("state") == "closed":
                return "закрыт без мержа"
            if st.get("state") != "merged":
                return ""
            if t == "merge":
                return "влит"
            tags = gl.tags_containing(_mr(gl, ref)[0], st.get("merge_sha", "")) if st.get("merge_sha") else []
            return f"выпущен: {sorted(tags)[0]}" if tags else ""
        if t in ("review", "approval"):
            sig = gl.mr_signals(gl.get_mr(ref)) if hasattr(gl, "mr_signals") else {}
            if t == "review":
                return "ревьюер назначен" if sig.get("reviewers") else ""
            need = max(1, int(sig.get("approvals_required", 1) or 1))
            return f"апрувов {sig['approved']}/{need}" if sig.get("approved", 0) >= need else ""
        if t == "ride":
            from ...services.facts import where_fix

            text = where_fix(gl, ref)
            ride = [ln for ln in text.splitlines() if "фикс есть" in ln and not ln.strip().startswith("adcu master")]
            ride += [ln for ln in text.splitlines() if "ветки с ней:" in ln and re.search(r"temp/|test/", ln)]
            return f"фикс в сборке заезда ({ride[0].strip()[:80]})" if ride else ""
        if t == "answer":
            cs = jira.comments_full(unit) if hasattr(jira, "comments_full") else []
            who = (p.get("who") or "").lower()
            from ...services.disclosure import role_of

            got = [
                c
                for c in cs
                if c.get("at", 0) > p["since"]
                and not role_of(c.get("body", ""))
                and (not who or who in f"{c.get('author', '')} {c.get('login', '')}".lower())
                and not c.get("mine")
            ]
            return f"ответ {got[-1].get('author') or got[-1].get('login')}" if got else ""
    except Exception:  # noqa: BLE001 — не проверилось — проверим в следующий раз
        return ""
    return ""  # package — событием mr.bump; manual — командой / статусом тикета


@registry.agent("prereqs.select")
def select(ctx, _p):
    """Единицы работы с открытыми пререквизитами; заодно — перенос старых ожиданий (task.<KEY>.wait: MR из needs)."""
    for unit, w in units.scan(ctx.ledger, "wait").items():
        if isinstance(w, dict) and w.get("needs") and not items(ctx.ledger, unit):
            from_needs(ctx, unit, w["needs"], source="wait")
    out = [
        {"unit": u}
        for u, v in units.scan(ctx.ledger, "prereqs").items()
        if isinstance(v, dict) and any(not p.get("done_at") for p in v.get("items") or [])
    ]
    ctx.log.info(f"prereqs: задач с открытыми пререквизитами — {len(out)}")
    return out


@registry.agent("prereqs.check")
def check(ctx, item: dict) -> dict:
    unit = item["unit"]
    done = []
    for p in open_items(ctx.ledger, unit):
        note = check_one(ctx, unit, p)
        if note:
            close(ctx, unit, p["id"], note)
            done.append(f"{p['what']} — {note}")
    _nudge(ctx, unit)
    resumed = maybe_resume(ctx, unit, done) if done else False
    return {"unit": unit, "done": len(done), "resumed": resumed}


def maybe_resume(ctx, unit: str, done: list[str]) -> bool:
    """Все пререквизиты задачи закрыты — продолжение задачи в очередь (тот же task_one: перечитает тикет и план)."""
    from ..inbox import queue

    if open_items(ctx.ledger, unit) or unit.startswith("mr:"):
        if done:
            ctx.report(unit, "дождались: " + "; ".join(done)[:300])
        return False
    why = "дождались: " + "; ".join(done)[:400] + " — продолжай отложенные шаги"
    wid = queue.enqueue(ctx, RESUME_KIND, f"{unit}@prereqs:{int(time.time())}", {"ticket": unit, "request": why})
    units.put(ctx.ledger, unit, "wait", None, dry=ctx.dry_run)
    ctx.report(unit, why[:300] + (" — продолжение задачи в очереди" if wid else ""))
    return bool(wid)


def _nudge(ctx, unit: str) -> None:
    """Висит дольше prereqs.nudge_days — один раз «❗ к тебе» (в дайджесте — шаг «напомнить» из close_plan)."""
    days = float(ctx.settings.get("prereqs.nudge_days", 2))
    rows, changed = items(ctx.ledger, unit), False
    for p in rows:
        if p.get("done_at") or p.get("nudged") or time.time() - p["since"] < days * 86400:
            continue
        ctx.report(
            unit,
            f"❗ к тебе: {int((time.time() - p['since']) // 86400)} дн. ждём — {p['what']}"
            + (f" (от {p['who']})" if p.get("who") else ""),
            once=f"prereq:{unit}:{p['id']}",
        )
        p["nudged"], changed = time.time(), True
    if changed:
        _save(ctx, unit, rows)


def steps(led, unit: str, nudge_days: float = 2) -> list[dict]:
    """Для close_plan: открытые пререквизиты — «ждём» (другие); дольше nudge_days — ещё «напомнить» (я)."""
    out = []
    for p in open_items(led, unit):
        age = int((time.time() - p["since"]) // 86400)
        out.append({"who": "другие", "what": f"ждём: {p['what']} ({age} дн.)"})
        if age >= nudge_days and p["type"] not in ("package", "ride"):
            out.append(
                {"who": "я", "what": f"напомнить{' ' + p['who'] if p.get('who') else ''}: {p['what']} ({age} дн.)"}
            )
    return out


@registry.agent("prereqs.report")
def report(ctx, results):
    results = [r for r in results if isinstance(r, dict)]
    ctx.log.info(
        f"prereqs готово: задач {len(results)}, выполнено {sum(r['done'] for r in results)}, "
        f"продолжено {sum(1 for r in results if r.get('resumed'))}"
    )
    return {"units": len(results)}


prereqs = registry.pipeline("prereqs", [Produce(lambda ctx: None), select, ForEach(check, on_error="collect"), report])
