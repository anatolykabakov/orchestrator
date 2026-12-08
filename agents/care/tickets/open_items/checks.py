"""Проверка пункта по виду (CHECKS: kind → закрыт? → заметка) и хвосты, которым ждать нечего (stale)."""

from __future__ import annotations

import re
import time

from orchestrator.services import units
from orchestrator.agents.care.tickets.open_items.aw import aw_check, aw_legacy_rm, clean_ride
from orchestrator.agents.care.tickets.open_items.store import UNMERGED, CONDITIONAL, open_list


def _mr(ref: str) -> tuple[str, int]:
    proj, _, iid = ref.rpartition("!")
    return proj, int(iid)


def _mr_gone(gl, mid: str) -> str:
    """MR уже влит или закрыт → «MR merged/closed» (пункт про его тред/CI/голову больше не ждёт)."""
    st = gl.mr_state(*_mr(mid)) or {}
    return f"MR {st['state']}" if st.get("state") in ("merged", "closed") else ""


def _ride_round(ctx, unit, p, t, ref) -> str:
    """Накат прошёл: бот уже объявил следующий или пост версии старше суток."""
    from orchestrator.agents.care.ride import ride_bot

    post = ride_bot.latest_post(ctx, max_age_h=20)
    return f"накат {ref} прошёл" if not post or post.get("version") != ref else ""


def _merge(ctx, unit, p, t, ref) -> str:
    gl = ctx.services.gitlab
    st = gl.mr_state(*_mr(ref)) or {}
    if st.get("state") == "closed":
        return UNMERGED
    if st.get("state") != "merged":
        return ""
    if t == "merge":
        return "влит"
    tags = gl.tags_containing(_mr(ref)[0], st.get("merge_sha", "")) if st.get("merge_sha") else []
    return f"выпущен: {sorted(tags)[0]}" if tags else ""


def _manual(ctx, unit, p, t, ref) -> str:
    """«Ждём мержа и тега …rc…» из needs, записанный до пункта build (dep_pin); «если …» — условие, а не ожидание
    (заведённые до CONDITIONAL)."""
    from orchestrator.agents.care.mr import dep_pin

    if CONDITIONAL.match(" ".join((p.get("what") or "").split())):
        return "условие плана («если …»), а не ожидание — закрытию не мешает"
    return dep_pin.built_dependency(ctx, unit, p.get("what", ""))


def _build(ctx, unit, p, t, ref) -> str:
    """ref — «пакет@проект»: сборка MR пакета по этой задаче или выпущенный stable."""
    from orchestrator.agents.care.mr import dep_pin

    name, _, project = ref.partition("@")
    mr = dep_pin.source_mr(ctx, unit, project)
    if not mr:  # MR пакета уже не открыт (влит/закрыт): ждать нечего — дальше пин на stable решает задача
        return "MR пакета больше не открыт (влит или закрыт)"
    built = dep_pin.mr_build(ctx, mr, name)
    return f"сборка {built}" if built else ""


def _review(ctx, unit, p, t, ref) -> str:
    gl = ctx.services.gitlab
    sig = gl.mr_signals(gl.get_mr(ref))
    if t == "review":
        return "ревьюер назначен" if sig.get("reviewers") else ""
    need = max(1, int(sig.get("approvals_required", 1) or 1))
    return f"апрувов {sig['approved']}/{need}" if sig.get("approved", 0) >= need else ""


def _ride(ctx, unit, p, t, ref) -> str:
    """Заезд — бег, снятый на сборке с фиксом (коммит прошивки бега), а не «фикс есть в ветке заезда»."""
    import datetime as dt

    from orchestrator.services.bags import DEFAULT_API, catalog
    from orchestrator.services.facts import ride_with_fix

    today = dt.date.today()
    since = today - dt.timedelta(days=int(ctx.settings.get("prereqs.ride_days", 14)))
    bag = ride_with_fix(ctx.services.gitlab, ref, catalog(DEFAULT_API, since, today, limit=300))
    return f"заезд со сборкой с фиксом: {bag}" if bag else ""


def _answer(ctx, unit, p, t, ref) -> str:
    from orchestrator.services.disclosure import role_of

    who = (p.get("who") or "").lower()
    got = [
        c
        for c in ctx.services.jira.comments_full(unit)
        if c.get("at", 0) > p["since"]
        and not role_of(c.get("body", ""))
        and not c.get("mine")
        and (not who or who in f"{c.get('author', '')} {c.get('login', '')}".lower())
    ]
    return f"ответ {got[-1].get('author') or got[-1].get('login')}" if got else ""


def _thread(ctx, unit, p, t, ref) -> str:
    gl = ctx.services.gitlab
    mid, _, tid = ref.partition("#")
    if gone := _mr_gone(gl, mid):
        return gone
    th = next((x for x in gl.unresolved_threads(mid) if x.get("id") == tid), None)
    if th is None:
        return "тред решён"
    v = str(th.get("last_voice") or "")
    return "ответил" if v == "me" or (v.startswith("ai:") and v != "ai:review") else ""


def _mr_ci(ctx, unit, p, t, ref) -> str:
    gl = ctx.services.gitlab
    return _mr_gone(gl, ref) or ("CI не красный" if (gl.ci(ref) or {}).get("status") != "failed" else "")


def _mr_head(ctx, unit, p, t, ref) -> str:
    gl = ctx.services.gitlab
    mid, _, sha = ref.partition("@")
    st = gl.mr_state(*_mr(mid)) or {}
    if st.get("state") in ("merged", "closed"):
        return f"MR {st['state']}"
    return "новый коммит" if sha and not str(st.get("sha", "")).startswith(sha) else ""


def _review_gap(ctx, unit, p, t, ref) -> str:
    rv = units.get(ctx.ledger, ref, "review")
    return "ревью задачи: чисто" if rv.get("done") or not rv.get("gaps") else ""


def _analysis(ctx, unit, p, t, ref) -> str:
    ar = units.get(ctx.ledger, ref, "analysis")
    return "выводы полные" if ar.get("complete") and not ar.get("missing") else ""


def _ticket_done(ctx, unit, p, t, ref) -> str:
    rows = ctx.services.jira.search(f"key = {ref}", limit=1)
    return "тикет закрыт" if rows and rows[0].get("status_category") == "done" else ""


def _job_green(ctx, unit, p, t, ref) -> str:
    proj, _, job = ref.partition("|")
    snap = ctx.ledger.get_state(f"ci.failing.{proj}", "") or ""
    return "больше не падает у других" if snap and f'"{job}"' not in snap else ""


def _jira_reply(ctx, unit, p, t, ref) -> str:
    key, _, cid = ref.partition("#")
    cs = ctx.services.jira.comments_full(key)
    at = next((c.get("at", 0) for c in cs if str(c.get("id")) == cid), None)
    return "ответил в тикете" if at is not None and any(c.get("at", 0) > at and c.get("mine") for c in cs) else ""


def _ride_check(ctx, unit, p, t, ref) -> str:
    """Разбор бэга по чек-листу (возможность ride_check) — запись полная."""
    res = units.get(ctx.ledger, unit, "ride_result") or {}
    if not res.get("ok"):
        return ""
    clean_ride(ctx, unit, ref.split("#")[0], res)
    return f"заезд разобран: {res.get('bag', '')}, запись полная"


def _legacy_rm(ctx, unit, p, t, ref) -> str:
    """Легаси удалён (после N чистых заездов)."""
    return aw_legacy_rm(ctx, unit, ref.split("#")[0])


def _mention(ctx, unit, p, t, ref) -> str:
    mm = ctx.services.mattermost
    me = getattr(mm.me(), "username", "")
    posts = mm.thread(ref)
    at = next((x.get("at", 0) for x in posts if x.get("post_id") == ref), None)
    mine = at is not None and any(x.get("at", 0) > at and x.get("author") == me for x in posts)
    return "ответил в треде" if mine else ""


CHECKS = {
    "ride_round": _ride_round,
    "merge": _merge,
    "release": _merge,
    "manual": _manual,
    "build": _build,
    "review": _review,
    "approval": _review,
    "ride": _ride,
    "answer": _answer,
    "thread": _thread,
    "mr_ci": _mr_ci,
    "mr_head": _mr_head,
    "review_gap": _review_gap,
    "analysis": _analysis,
    "ticket_done": _ticket_done,
    "job_green": _job_green,
    "jira_reply": _jira_reply,
    "aw_formula": aw_check,  # ref — нода; гейт формулы по MR задачи (прежние виды — так же)
    "aw_contract": aw_check,
    "aw_gate": aw_check,
    "ride_check": _ride_check,
    "aw_legacy_rm": _legacy_rm,
    "mention": _mention,
}


# 04.12 «какие задачи можно закрыть»: ADAS-55566 — «lock не перегенерирован, ждём ldw/0.2.1» (сбои шагов 26.11, оба
# MR давно влиты, ревью чисто), ADAS-54976 — «ступень 2 — отдельное задание» (итог ступени 1, ступень 2 влита),
# ADAS-55267 — «ждём мерж adas-spec!163» (влит). Пункты без своей проверки висели до срока, чат верил им больше ревью.
_TICKET = re.compile(r"[A-Z][A-Z0-9]+-\d+")
_REF = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+)!(\d+)\b")
# хвосты работы: что по ходу «ждали» или «не вышло»; заезды, разбор заезда, пробелы ревью, упоминания, шаги «до
# закрытия» (их пересчитывает close_plan) — не трогаем: они про то, что ещё не сделано или не подтверждено
_TAIL_KINDS = ("note", "manual", "merge", "release", "build", "package", "mr_ci", "mr_head", "thread")
_KEEP_SRC = ("close_plan", "ride_review", "follow", "aw", "task_review")


def done_tickets(ctx, unit_keys) -> set[str]:
    """Тикеты из списка, закрытые в Jira (один запрос)."""
    keys = sorted({u for u in unit_keys if _TICKET.fullmatch(u)})
    if not keys or not ctx.services.jira:
        return set()
    try:
        rows = ctx.services.jira.search(f"key in ({', '.join(keys)}) AND statusCategory = Done", limit=len(keys))
    except Exception:  # noqa: BLE001 — Jira не ответила — проверим в следующий раз
        return set()
    return {r.get("key") or r.get("id") for r in rows or []}


def stale(ctx, unit: str) -> dict[str, str]:
    """Пункты-хвосты, которым ждать уже нечего → {id: заметка}: работа сделана (MR задачи влиты, ревью без
    пробелов) или все MR, которых ждал пункт, влиты."""
    tails = [p for p in open_list(ctx.ledger, unit) if p["kind"] in _TAIL_KINDS and p.get("src") not in _KEEP_SRC]
    if not tails or not _TICKET.fullmatch(unit):
        return {}
    try:
        mrs = ctx.services.gitlab.mrs_for_ticket(unit, state="all") or []
    except Exception:  # noqa: BLE001
        return {}
    state = {m["id"]: m.get("state", "") for m in mrs}
    rv = units.get(ctx.ledger, unit, "review") or {}
    ar = units.get(ctx.ledger, unit, "analysis") or {}
    # задача-анализ: вместо ревью кода — проверка выводов (analysis_review); полные выводы = ревью без пробелов
    # (04.12 ADAS-55514: MR влиты, выводы полные, а «работа сделана» не наступала — ревью кода у анализа нет)
    reviewed = (bool(rv) and not rv.get("gaps")) or (bool(ar) and ar.get("complete") and not ar.get("missing"))
    done = (
        reviewed
        and any(s == "merged" for s in state.values())
        and all(s in ("merged", "closed") for s in state.values())
    )

    def mr_of(ref: str) -> str:
        hits = [m for m in state if m == ref or m.endswith("/" + ref)]
        return hits[0] if len(hits) == 1 else ""

    out = {}
    for p in tails:
        if done:
            out[p["id"]] = "работа сделана: MR задачи влиты, " + (
                "ревью без пробелов" if rv and not rv.get("gaps") else "выводы анализа полные"
            )
            continue
        refs = [f"{a}!{b}" for a, b in _REF.findall(p.get("what", ""))]
        ids = [mr_of(r) for r in refs]
        # только влитые: закрытый без мержа — не «дождались» (UNMERGED), пункт ждёт решения человека
        if refs and all(ids) and all(state[i] == "merged" for i in ids):
            out[p["id"]] = "MR, которых ждал пункт, влиты: " + ", ".join(i.rsplit("/", 1)[-1] for i in ids)
    return out


def check_one(ctx, unit: str, p: dict) -> str:
    """Закрыт → короткая заметка; нет / не проверить — ''."""
    t, ref = p["kind"], p["ref"]
    old = re.match(r"^ride:(\d{4}\.\d+\.\d+):", ref) if t == "note" else None
    if old:  # записанные до правила ride_round — note с ключом ride:<версия>:…
        t, ref = "ride_round", old.group(1)
    check = CHECKS.get(t)
    if check:
        try:
            return check(ctx, unit, p, t, ref)
        except Exception:  # noqa: BLE001 — не проверилось — в следующий раз
            return ""
    # своей проверки нет (note): висит до срока; package — событием mr.bump, step — close_plan
    if t == "note" and time.time() - p["since"] > float(ctx.settings.get("open_items.expire_days", 14)) * 86400:
        return "истёк срок без проверки"
    return ""
