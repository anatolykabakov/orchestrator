"""digest — actionable статус тикетов+MR (orchestra-стиль), тикет-центрично.

Поток: сигналы (Jira+GitLab) → ДЕТЕРМИНИРОВАННО классифицировать «у кого мяч» и
слинковать MR в тикет по ADAS-NNNNN → ОДИН qwen-батч на прозу → рендер по секциям,
тикет одним блоком с его цепочкой MR. Бакет считает код, строку пишет LLM.

Статус задачи с MR — ход в ФОРКЕ сессии задачи (orc-reader): видит всю историю, саму сессию не
засоряет (форк удаляется). Холодная — сперва ход восстановления контекста (он остаётся в сессии
задачи: это контекст задачи, а не шум дайджеста). Сессия знает решения, отложенное и свои ответы ревьюерам — статус
информативнее цифр GitLab. Задачи без MR и упавшие статус-ходы — в общий батч (как раньше).
"""

from __future__ import annotations

import os
import re
from collections import Counter

from ..core import Produce
from ..core import registry
from .taskctx import (
    READER,
    delta_note,
    mark_seen,
    open_task_session,
    parent_ticket,
    session_key,
    task_session,
    tracedir,
    workspace,
)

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


_BUCKET_RU = {
    "waiting_author": "мяч у тебя",
    "stuck": "застрял без ревьюеров",
    "ready": "готов к мержу",
    "waiting_rereview": "ждёт повторного ревью",
    "waiting_review": "ждёт ревью",
    "draft": "черновик",
    "stale": "без движения",
    "no_mr": "без MR",
}

STATUS_TURN = """Утренний статус по задаче {who} для дайджеста. Свежие факты (посчитаны кодом):
{facts}

Ты знаешь задачу по этой сессии — опирайся на неё; инструменты — только чтобы проверить свежий
факт, не перечитывай всё заново. Ничего не правь.
Ответь блоком (2–4 короткие строки, по-русски, без воды):
=== status ===
<где задача сейчас; что блокирует; следующий шаг и чей ход. Если в твоих прошлых ответах
ревьюерам есть спорное, непроверенное или незакрытое — назови тред прямо.>"""


# --- чистая доменная логика (офлайн-тесты) ---------------------------------
def thread_split(threads: list[dict], me: str) -> dict:
    """Открытые треды: ждут меня (последний ответ не мой) / ждут ревьюера (ответил я) по авторам."""
    wait_me, wait_rev = 0, Counter()
    for t in threads or []:
        if t.get("resolved") or not t.get("resolvable", True):
            continue
        if me and t.get("last_author") == me:
            wait_rev[t.get("author", "?")] += 1
        else:
            wait_me += 1
    return {"wait_me": wait_me, "wait_rev": dict(wait_rev)}


def threads_line(r: dict) -> str:
    """'2 ждут тебя · 7 ждут ревьюера (nikita.guzhva 5, daniil.rostilov 2)' или ''."""
    parts = []
    if r.get("wait_me"):
        parts.append(f"{r['wait_me']} ждут тебя")
    rev = r.get("wait_rev") or {}
    if rev:
        who = ", ".join(f"{a} {n}" for a, n in sorted(rev.items(), key=lambda x: -x[1]))
        parts.append(f"{sum(rev.values())} ждут ревьюера ({who})")
    return " · ".join(parts)


def parse_status(text: str) -> str:
    """Блок === status === из ответа сессии → до 5 строк или ''."""
    m = re.search(r"===\s*status\s*===\s*(.+)", text or "", re.S)
    if not m:
        return ""
    lines = []
    for ln in m.group(1).splitlines():
        ln = ln.strip().lstrip("-•* ").strip()
        if ln.startswith("==="):
            break
        if ln:
            lines.append(ln)
    return "\n".join(lines[:5])


def unit_facts(u: dict) -> str:
    """Свежие факты по задаче для статус-хода (детерминированно, из сигналов GitLab/Jira)."""
    out = []
    if u["kind"] == "ticket":
        out.append(f"Jira: {u['key']} [{u.get('status', '')}] {u.get('title', '')}")
    for r in u["mrs"]:
        tl = threads_line(r)
        out.append(
            f"- {r['id']} · {_BUCKET_RU.get(r['bucket'], r['bucket'])} · CI {r.get('ci')} · "
            f"конфликт {'да' if r.get('has_conflicts') else 'нет'} · апрувы "
            f"{r.get('approved', 0)}/{r.get('approvals_required', 0)} · ревьюеров "
            f"{r.get('reviewers', 0)} · без движения {r.get('updated_days', 0)} дн"
            + (f" · треды: {tl}" if tl else " · открытых тредов нет")
        )
    return "\n".join(out)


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
    me = getattr(gl, "me", lambda: "")()
    mrs = []
    for m in gl.open_mrs():
        sig = gl.mr_signals(m)
        sig.update(thread_split(m.get("threads", []), me))
        sig["mr"] = m  # полный MR — для сессии задачи (ветка/sha/треды)
        sig["bucket"] = classify_mr(sig)
        sig["key"] = extract_key(sig.get("title", ""), m.get("branch", ""), sig["id"])
        mrs.append(sig)
    units = build_units(tickets, mrs)
    ctx.log.info(f"digest: тикетов {len(tickets)}, MR {len(mrs)}, юнитов {len(units)}")
    return units


def _slug(key: str) -> str:
    return re.sub(r"[^\w.-]+", "-", key.removeprefix("opencode.session."))


def _unit_session(ctx, u: dict, budget: dict) -> str:
    """Статус-ход в сессии задачи → строки статуса или '' (тогда батч)."""
    mrs = [r for r in u["mrs"] if r.get("mr")]
    if not mrs:
        return ""
    first = mrs[0]["mr"]
    ticket = u["key"] if u["kind"] == "ticket" else parent_ticket(first)
    key = session_key(first, ticket)
    sid = task_session(ctx, key)
    if not sid:  # холодный старт — в пределах бюджета (None = без ограничения)
        if budget["cold"] is not None:
            if budget["cold"] <= 0:
                return ""
            budget["cold"] -= 1
    timeout = int(ctx.settings.get("digest.turn_timeout", 600))
    sid, prefix = open_task_session(ctx, key, ticket, first, "digest-ctx", sid=sid, timeout=timeout)
    if not sid:
        return ""
    for r in mrs[1:]:  # дельта и «видел» по остальным MR задачи
        prefix += delta_note(ctx, key, r["mr"])
        mark_seen(ctx, key, r["mr"]["id"], r["mr"].get("sha", ""))
    # статус-ход в ФОРКЕ сессии задачи: видит всю историю, но сессию задачи не засоряет;
    # транскрипт форка — в traces, сам форк удаляем
    oc = ctx.services.opencode
    final, fork_sid = oc.run(
        prefix + STATUS_TURN.format(who=ticket or first["id"], facts=unit_facts(u)),
        cwd=workspace(ctx),
        resume=sid,
        fork=True,
        agent=READER,
        timeout=timeout,
        stream_path=os.path.join(tracedir(ctx), f"oc-digest-{ctx.run_id}.jsonl"),
    )
    if fork_sid and fork_sid != sid:
        oc.dump_session(
            fork_sid,
            workspace(ctx),
            os.path.join(tracedir(ctx), f"oc-digest-{ctx.run_id}-{_slug(key)}.md"),
        )
        oc.delete_session(fork_sid, workspace(ctx))
    return parse_status(final)


@registry.agent("digest.narrate")
def narrate(ctx, units):
    """Статус задач с MR — из их сессий; остальное — один qwen-батч: строка «почему + что делать»
    на каждый MR и тикет-без-MR."""
    oc = getattr(ctx.services, "opencode", None)
    if oc is not None and ctx.settings.get("digest.sessions", True):
        budget = {"cold": ctx.settings.get("digest.max_cold_starts")}
        for u in units:
            if u["bucket"] == "stale" or not u["mrs"]:
                continue
            try:
                note = _unit_session(ctx, u, budget)
            except Exception as e:  # noqa: BLE001 — задача уйдёт в батч, дайджест не падает
                ctx.log.warn(f"digest session {u['key']}: {type(e).__name__}: {e}")
                note = ""
            if note:
                u["note"], u["from_session"] = note, True
    items = []  # (unit, mr|None)
    for u in units:
        if u["bucket"] == "stale" or u.get("from_session"):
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
                f"треды: ждут автора={r.get('wait_me', r.get('unresolved'))}, "
                f"ждут ревьюера={sum((r.get('wait_rev') or {}).values())} | "
                f"conflicts={r.get('has_conflicts')} | "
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


def _note_lines(note: str) -> list[str]:
    lines = [ln for ln in (note or "").splitlines() if ln.strip()]
    return [("     → " if i == 0 else "       ") + ln for i, ln in enumerate(lines)]


def _mr_lines(r: dict, with_note: bool) -> list[str]:
    out = [f"  {_MARK.get(r['bucket'], '')} {r['id'].split('/')[-1]}  {r.get('title', '')[:50]}"]
    tl = threads_line(r)
    if tl:
        out.append(f"       треды: {tl}")
    if with_note and r.get("note"):
        out += _note_lines(r["note"])
    return out


@registry.agent("digest.render")
def render(ctx, units):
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
                out += _note_lines(u.get("note", ""))  # статус задачи (сессия) / тикет без MR
                for r in u["mrs"]:
                    out += _mr_lines(r, with_note=not u.get("from_session"))
            else:
                r = u["mrs"][0]
                out += _mr_lines(r, with_note=not u.get("from_session"))
                if u.get("from_session"):
                    out += _note_lines(u["note"])
    text = "\n".join(out)
    ctx.log.info(out[0])  # в лог — только шапка; полный текст печатает CLI
    # опциональная доставка в Mattermost (под acting-гейтом)
    target = ctx.settings.get("digest.notify_channel")
    mm = getattr(ctx.services, "mattermost", None)
    if target and mm and ctx.acting("post digest", target):
        mm.post(target, text)
    return {"digest": text, "counts": dict(counts)}


digest = registry.pipeline("digest", [Produce(_collect), narrate, render])
