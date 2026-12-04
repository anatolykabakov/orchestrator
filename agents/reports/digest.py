"""digest — actionable статус тикетов+MR, тикет-центрично.

Поток: сигналы (Jira+GitLab) → ДЕТЕРМИНИРОВАННО классифицировать «у кого мяч» и
слинковать MR в тикет по ADAS-NNNNN → ОДИН qwen-батч на прозу → рендер по секциям,
тикет одним блоком с его цепочкой MR. Бакет считает код, строку пишет LLM.

Статус задачи с MR — ход в ФОРКЕ сессии задачи (orc-reader): видит всю историю, саму сессию не
засоряет (форк удаляется). Холодная — сперва ход восстановления контекста (он остаётся в сессии
задачи: это контекст задачи, а не шум дайджеста). Сессия знает решения, отложенное и свои ответы ревьюерам — статус
информативнее цифр GitLab. Задачи без MR и упавшие статус-ходы — в общий батч (как раньше).
"""

from __future__ import annotations

import datetime
import os
import re
import time
from collections import Counter

from orchestrator.core import Produce
from orchestrator.core import registry
from orchestrator.agents import prompts
from orchestrator.agents.care.tickets.ticket_mrs import my_tickets
from orchestrator.agents.taskctx import (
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
from orchestrator.services.units import when as _when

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

EVENTS_DAYS = 3  # окно событий при первом статусе задачи
EVENTS_LIMIT = 40  # последних событий в промпт
_PERMALINK = re.compile(r"https?://time\.e-kama\.com/[\w.-]+/pl/([a-z0-9]{26})")
_ROBOT = re.compile(r"GitLab Robot|mentioned this issue in", re.I)


def _clip(text: str, n: int = 300) -> str:
    t = re.sub(r"<!--.*?-->", "", text or "", flags=re.S)
    t = " ".join(t.split())
    return t if len(t) <= n else t[: n - 1] + "…"


def _events_key(u: dict) -> str:
    slug = re.sub(r"[^\w.-]+", "-", u["key"] or u["mrs"][0]["id"])
    return f"task.{slug}.digest_at"


def events_since(ctx, u: dict) -> float:
    v = ctx.ledger.get_state(_events_key(u), "") or ""
    try:
        return float(v)
    except ValueError:
        return time.time() - EVENTS_DAYS * 86400


def collect_events(ctx, u: dict, since: float) -> list[str]:
    """События по задаче с момента since, хронологически (детерминированно, без LLM):
    реплики в обсуждениях её MR (люди и агент), апрувы/Draft; комменты и смена статуса в Jira;
    посты MM с ключом тикета и новые ответы в MM-тредах, на которые ссылаются MR/Jira."""
    gl = ctx.services.gitlab
    jira = ctx.services.jira
    mm = ctx.services.mattermost
    me = gl.me() if gl else ""
    ev: list[tuple[float, str]] = []
    link_texts: list[str] = []
    for r in u["mrs"]:
        link_texts.append((r.get("mr") or {}).get("description", ""))
        try:
            notes = gl.mr_notes(r["id"])
        except Exception as e:  # noqa: BLE001 — источник недоступен: без его событий
            ctx.log.warn(f"digest events {r['id']}: {type(e).__name__}")
            u["events_partial"] = True  # курсор не двигаем: события покажет следующий дайджест (27.11, ревью)
            continue
        short = r["id"].split("/")[-1]
        for n in notes:
            link_texts.append(n["text"])
            if n["at"] <= since:
                continue
            who = "агент (от тебя)" if n["agent"] else ("ты" if n["author"] == me else n["author"])
            where = f" {n['path']}:{n['line']}" if n["path"] else ""
            ev.append((n["at"], f"[GitLab {short}{where}] {who}: {_clip(n['text'])}"))
    key = u["key"] if u["kind"] == "ticket" else ""
    if key:
        try:
            for c in jira.comments_full(key):
                if _ROBOT.search(f"{c['author']} {c['body'][:200]}"):
                    continue
                link_texts.append(c["body"])
                if c["at"] > since:
                    ev.append((c["at"], f"[Jira] {c['author']}: {_clip(c['body'])}"))
        except Exception as e:  # noqa: BLE001
            ctx.log.warn(f"digest events jira {key}: {type(e).__name__}")
            u["events_partial"] = True
    if key:
        sk, cur = f"task.{key}.jira_status", u.get("status", "")
        prev = ctx.ledger.get_state(sk, "") or ""
        if prev and cur and prev != cur:
            ev.append((time.time(), f"[Jira] статус: {prev} → {cur}"))
        if cur and not ctx.dry_run:
            ctx.ledger.set_state(sk, cur)
    posts = []
    try:  # поиск MM режет «ADAS-52774» на слова — берём только посты, где ключ есть дословно
        posts += [p for p in (mm.search(f'"{key}"') if key else []) if key in p["text"]]
    except Exception as e:  # noqa: BLE001
        ctx.log.warn(f"digest events mm search {key}: {type(e).__name__}")
        u["events_partial"] = True
    for pid in sorted(set(_PERMALINK.findall("\n".join(link_texts)))):
        try:
            posts += [{**p, "linked": True} for p in mm.thread(pid)]
        except Exception as e:  # noqa: BLE001
            ctx.log.warn(f"digest events mm thread {pid}: {type(e).__name__}")
            u["events_partial"] = True
    seen = set()
    for p in posts:
        if p["post_id"] in seen or p["at"] <= since:
            continue
        seen.add(p["post_id"])
        if len(set(re.findall(r"ADAS-\d+", p["text"]))) > 2:  # сводки/дайджесты — не обсуждение
            continue
        tag = "MM тред" if p.get("linked") else "MM"
        ev.append((p["at"], f"[{tag}] {p['author']}: {_clip(p['text'])}"))
    ev.sort(key=lambda x: x[0])
    return [f"- {_when(at)} {line}" for at, line in ev][-EVENTS_LIMIT:]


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


def _journal(ctx, u: dict) -> str:
    """Свежий журнал работы (services/units: что демон заметил и сделал — «падает у всех», откат пина, факты из
    тредов) — в факты статус-хода: модель не советует того, что демон уже выяснил (перезапуск CI, который падает
    у всех)."""
    from orchestrator.services import units as unitstore

    keys = [u["key"]] if u.get("kind") == "ticket" else []
    keys += [
        unitstore.unit({"id": r["id"], "title": r.get("title", ""), "branch": r.get("branch", "")}) for r in u["mrs"]
    ]
    since = time.time() - 2 * 86400
    seen, lines = set(), []
    for k in dict.fromkeys(keys):
        for e in unitstore.events(ctx.ledger, k, 6):
            if e.get("at", 0) >= since and e["text"] not in seen:
                seen.add(e["text"])
                lines.append(f"- {e['src']}: {e['text'][:200]}")
    return ("\nЖурнал работы (демон, 2 суток):\n" + "\n".join(lines[-6:])) if lines else ""


def classify_mr(s: dict) -> str:
    if s.get("draft"):
        return "draft"
    if s.get("has_conflicts") or s.get("ci") == "failed":
        return "waiting_author"
    if s.get("unresolved", 0) > 0:
        return "waiting_rereview" if s.get("last_by_me") else "waiting_author"
    if s.get("reviewers", 0) == 0 and s.get("approved", 0) == 0:
        return "stuck"  # ревьюер не назначен — ход мой (раньше 2 дня числился «ждут других»: claude-plugins!8)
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
# run_id → чего нет в дайджесте этого прогона (Jira/GitLab недоступны) — строка под шапкой compose
_DEGRADED: dict[str, list[str]] = {}


def _down(e: Exception) -> str:
    """Причина недоступности сервиса коротко: «HTTP 401», «таймаут», иначе тип исключения."""
    code = getattr(e, "code", None)
    if code:
        return f"HTTP {code}"
    return "таймаут" if "timed out" in str(e) else type(e).__name__


def _tickets(ctx) -> tuple[list[dict], str]:
    """Мои тикеты; Jira недоступна — последний кэш my_tickets (опросы джоб обновляют его каждые минуты) и пометка.
    27–30.11: таймаут поиска Jira ронял весь дайджест — за 14 дней дошёл 8 раз."""
    try:
        return my_tickets(ctx), ""
    except Exception as e:  # noqa: BLE001 — дайджест без свежих тикетов лучше, чем никакого
        try:
            got = ctx.ledger.get_json("my_tickets", {}) or {}
        except ValueError:
            got = {}
        at = float(got.get("at", 0) or 0)
        why = f"Jira недоступна ({_down(e)})"
        if not at:
            return [], f"{why} — задачи не показаны"
        return got.get("tickets") or [], f"{why} — задачи из кэша от {time.strftime('%d.%m %H:%M', time.localtime(at))}"


def _collect(ctx) -> list[dict]:
    gl = ctx.services.gitlab
    tickets, note = _tickets(ctx)
    notes = [note] if note else []
    try:
        me, opened = gl.me(), gl.open_mrs()
    except Exception as e:  # noqa: BLE001 — 29.11: 401 GitLab весь день — дайджеста не было вовсе
        me, opened = "", []
        notes.append(f"GitLab недоступен ({_down(e)}) — MR не показаны")
    if notes:
        ctx.log.warn("digest: " + "; ".join(notes))
        _DEGRADED[ctx.run_id] = notes
    mrs = []
    for m in opened:
        sig = gl.mr_signals(m)
        sig.update(thread_split(m.get("threads", []), me))
        sig["mr"] = m  # полный MR — для сессии задачи (ветка/sha/треды)
        sig["bucket"] = classify_mr(sig)
        sig["key"] = extract_key(sig.get("title", ""), m.get("branch", ""), sig["id"])
        mrs.append(sig)
    units = build_units(tickets, mrs)
    ctx.log.info(f"digest: тикетов {len(tickets)}, MR {len(mrs)}, юнитов {len(units)}")
    return units


def _mark_events(ctx, units: list[dict], started: float) -> None:
    """Следующий статус покажет события после начала этого прогона (dry не сдвигает)."""
    if ctx.dry_run:
        return
    for u in units:
        if "events_since" in u and not u.get("events_partial"):
            ctx.ledger.set_state(_events_key(u), str(started))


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
    from orchestrator.agents.taskctx import needs_rotation

    if needs_rotation(ctx, key):
        # 26.11 (ревью сессий): статус дня ротировал сессии задач (5 из 22 ротаций за неделю) и форкал историю на
        # 160–187 тыс. токенов. Разросшаяся сессия — ротирует сама задача своим ходом; статус — батчем
        return ""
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
    prompt = prompts.render(
        "digest.status",
        tools=prompts.tools_note(sid),
        context=prefix,
        who=ticket or first["id"],
        since=_when(u.get("events_since", 0)),
        events="\n".join(u.get("events") or []) or "(новых событий нет)",
        facts=unit_facts(u) + _journal(ctx, u),
    )
    final, fork_sid = oc.run(
        prompt,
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
    started = time.time()
    for u in units:  # события с прошлого статуса — и в статус-ход сессии, и в батч
        if u["bucket"] == "stale":
            continue
        u["events_since"] = events_since(ctx, u)
        try:
            u["events"] = collect_events(ctx, u, u["events_since"])
        except Exception as e:  # noqa: BLE001
            ctx.log.warn(f"digest events {u['key']}: {type(e).__name__}: {e}")
            u["events"], u["events_partial"] = [], True
    oc = ctx.services.opencode
    if ctx.settings.get("digest.sessions", True):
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
        _mark_events(ctx, units, started)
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
        if u.get("events"):  # самое свежее по задаче — в строку батча
            lines[-1] += " | новое: " + " ; ".join(_clip(e, 160) for e in u["events"][-2:])
    prompt = (
        "Статус-ассистент. Для КАЖДОГО пункта ниже — ОДНА короткая строка по-русски: "
        "почему он в этом состоянии и что сделать дальше (конкретное действие, без воды). "
        "Формат строго `N) текст`.\n\n" + "\n".join(lines)
    )
    try:
        out = ctx.services.opencode.ask(prompt)
        notes = {}
        for ln in out.splitlines():
            m = re.match(r"\s*(\d+)\)\s*(.+)", ln)
            if m:
                notes[int(m.group(1))] = m.group(2).strip()
        for i, (u, r) in enumerate(items, 1):
            (r if r is not None else u)["note"] = notes.get(i, "")
    except Exception as e:  # noqa: BLE001
        ctx.log.warn(f"digest narrate: {type(e).__name__}: {e}")
        for u in units:  # события собраны, но не рассказаны — следующий дайджест покажет их снова
            u["events_partial"] = True
    _mark_events(ctx, units, started)
    return units


NOTE_MAX = 220  # дайджест читают с телефона: статус задачи — одна строка


def _note_lines(note: str) -> list[str]:
    """Статус задачи → одна строка «→ …» (первая непустая, не длиннее NOTE_MAX)."""
    line = next((ln.strip() for ln in (note or "").splitlines() if ln.strip()), "")
    if not line:
        return []
    if len(line) > NOTE_MAX:  # по концу предложения в пределах лимита, иначе по слову
        cut = line[:NOTE_MAX]
        end = max(cut.rfind(". "), cut.rfind("; "), cut.rfind(" — "))
        line = cut[: end + 1].rstrip(" ;—") if end > NOTE_MAX // 3 else cut[: NOTE_MAX - 1].rsplit(" ", 1)[0] + "…"
    return ["     → " + line]


STALE_DAYS = 2  # MR без движения дольше — пометка «N дн. без движения»


def _idle_days(r: dict, now: float | None = None) -> int:
    ts = (r.get("mr") or {}).get("updated_at") or r.get("updated_at") or ""
    try:
        t = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0
    return int(((now or time.time()) - t) // 86400)


def _mr_lines(r: dict, with_note: bool) -> list[str]:
    idle = _idle_days(r)
    tail = f"   ⏸ {idle} дн. без движения" if idle >= STALE_DAYS else ""
    out = [f"  {_MARK.get(r['bucket'], '')} {mlink(r)}  {r.get('title', '')[:50]}{tail}"]
    tl = threads_line(r)
    if tl:
        out.append(f"       треды: {tl}")
    if with_note and r.get("note"):
        out += _note_lines(r["note"])
    return out


def _state(ctx, key: str) -> dict:
    import json

    try:
        return ctx.ledger.get_json(key, {})
    except (ValueError, TypeError):
        return {}


def tlink(key: str) -> str:
    """Ключ тикета → ссылка Markdown на Jira (дайджест читают в MM — ключ должен кликаться)."""
    from orchestrator.services import identity

    return f"[{key}]({identity.jira_url().rstrip('/')}/browse/{key})" if key else key


def mlink(r: dict) -> str:
    """MR → «[!iid](url)» (короткое имя репы!iid как текст ссылки)."""
    ref = r.get("id", "").split("/")[-1]
    url = r.get("web_url") or (r.get("mr") or {}).get("web_url") or ""
    return f"[{ref}]({url})" if url else ref


def pipeline_line(ctx, key: str) -> str:
    """Где задача в конвейере (из ledger, без запросов): MR k из n по плану, ревью задачи, выводы анализа."""
    from orchestrator.services import units as unitstore

    line = unitstore.pipeline(unitstore.load(ctx.ledger, key))
    return "     ⚙ " + line if line else ""


def model_health(ctx, hours: int = 24) -> list[str]:
    """Здоровье локальной модели: ходы без итога, битый JSON, длительность ходов, сделано само против «к тебе».
    Поползли — первый сигнал, что юзкейсу не хватает модели (оценка 14.11)."""
    import json as _json
    import time as _t

    from orchestrator.services.engines.opencode import _turns_log

    since = _t.time() - hours * 3600
    turns = []
    try:
        with open(_turns_log(), encoding="utf-8") as f:
            for ln in f:
                try:
                    r = _json.loads(ln)
                except ValueError:
                    continue
                if r.get("at", 0) >= since and not r.get("retry"):  # попытка с повтором — не отдельный ход
                    turns.append(r)
    except OSError:
        pass
    out = []
    if turns:
        durs = sorted(r.get("dur", 0) for r in turns)
        no_text = sum(1 for r in turns if not r.get("ok"))
        js = [r for r in turns if "json_ok" in r]
        bad_js = sum(1 for r in js if not r["json_ok"])
        p90 = durs[min(len(durs) - 1, int(len(durs) * 0.9))]
        out.append(
            f"  ходов {len(turns)}: без итога {no_text} ({no_text * 100 // len(turns)}%), "
            f"JSON не разобран {bad_js} из {len(js)}; ход в среднем {sum(durs) / len(durs) / 60:.1f} мин, "
            f"p90 {p90 / 60:.1f} мин, самый долгий {durs[-1] / 60:.0f} мин"
            + (
                f"; таймаутов {sum(1 for r in turns if r.get('rc') == 'timeout')}"
                if any(r.get("rc") == "timeout" for r in turns)
                else ""
            )
            + (
                f"; ожидание слота в среднем {sum(r.get('wait', 0) for r in turns) / len(turns) / 60:.1f} мин"
                if any(r.get("wait") for r in turns)
                else ""
            )
        )
    try:
        rows = ctx.ledger._q("SELECT action, status FROM audit WHERE at > ?", (since,))
    except Exception:  # noqa: BLE001
        rows = []
    done = sum(
        1
        for r in rows
        if r["action"]
        in ("fix_comments.fix", "gitlab_comments.fix", "fix_pipeline.code_fix", "fix_pipeline.lint_fix", "work.done")
        and r["status"] == "ok"
    )
    human = sum(1 for r in rows if r["action"].endswith(".human") or r["status"] == "human")
    if done or human:
        out.append(f"  сделано само {done}, отдано тебе {human}")
    return out


def job_problems(ctx, hours: int = 24) -> list[str]:
    """Прогоны partial/error за сутки по джобам: сколько и последняя причина (статус partial — 99125a2)."""
    import time as _t

    try:
        rows = ctx.ledger._q(
            "SELECT job, status, detail, started FROM runs WHERE started > ? AND status IN "
            "('partial','error') ORDER BY started DESC",
            (_t.time() - hours * 3600,),
        )
    except Exception:  # noqa: BLE001
        return []
    by: dict = {}
    for r in rows:
        by.setdefault(r["job"], []).append(r)
    return [
        f"  {job}: {len(rs)} раз(а), последний — {rs[0]['status']}: {(rs[0]['detail'] or '')[:140]}"
        for job, rs in sorted(by.items())
    ]


def pending_commands(ctx) -> list[str]:
    """Вопросы демона, ждущие команды в чате: закрыть, перевести в ревью, принять уроки."""
    from orchestrator.services import units as unitstore

    out = []
    # мои незакрытые тикеты (кэш jira-close, my_tickets): закрыл руками — вопрос снят (15.11: ADAS-53560, 52766
    # висели в «ждут команды» после ручного закрытия). Кэша нет — не фильтруем.
    cached = _state(ctx, "my_tickets").get("tickets")
    open_ = {t.get("id") or t.get("key") for t in cached} if cached else None
    asked = {
        k.split(":")[1]
        for (k,) in ctx.ledger._q("SELECT key FROM done WHERE kind='notify' AND key LIKE 'jira_close.ask:%'")
    }
    for key in sorted(asked):
        if open_ is not None and key not in open_:
            continue
        if unitstore.load(ctx.ledger, key)["is_analysis"]:
            continue  # вопрос задан до того, как задачу признали анализом (ADAS-54609) — снят
        if not ctx.ledger.done("jira_close", key):
            out.append(f"  `закрой {key}` — {tlink(key)}: все MR смержены")
    for (k,) in ctx.ledger._q("SELECT key FROM done WHERE kind='notify' AND key LIKE 'analysis_review:%:ok'"):
        key = k.split(":")[1]
        if open_ is not None and key not in open_:
            continue
        if not ctx.ledger._q("SELECT 1 FROM audit WHERE action='jira.to_review' AND target=?", (key,)):
            out.append(f"  `в ревью {key}` — {tlink(key)}: выводы по всем пунктам есть")
    d = os.path.join(os.path.dirname(ctx.ledger.path) or ".", "lessons")
    for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if f.endswith(".json"):
            key, when = f[:-5], ""
            try:
                import time

                from orchestrator.agents.care.tickets.lessons import _load

                at = float(_load(os.path.join(d, f)).get("at") or 0)
                left = at + float(ctx.settings.get("lessons.auto_accept_h", 24)) * 3600 - time.time()
                when = f", приму сам через {max(left, 0) / 3600:.0f} ч (вето: `отклони уроки {key}`)"
            except (OSError, ValueError, TypeError):
                pass
            out.append(f"  `прими уроки {key}` — {tlink(key)}: предложения в рунбуки{when}")
    return out


@registry.agent("digest.render")
def render(ctx, units):
    text, counts = compose(ctx, units)
    # опциональная доставка в Mattermost (под acting-гейтом)
    target = ctx.settings.get("digest.notify_channel") or ctx.settings.get("notify.channel")
    mm = ctx.services.mattermost
    if target and mm:
        from orchestrator.runtime.runner import _chunks

        from orchestrator.runtime import notify

        lines = text.splitlines()

        def _post():
            # 22.11: дайджест перерос лимит поста MM — режем по строкам; 24.11: в тред дня «📋 Статус · ДД.ММ» (корень —
            # строка счётчиков последней выдачи, правится), а не корнями в канал по 2 поста на выдачу
            head = f"📋 **Статус · {notify.day_label()}** — {time.strftime('%H:%M')}: " + (lines[0] if lines else "")
            root = notify.daily_root(ctx, mm, target, "status", head)
            notify.daily_update(ctx, mm, "status", head)
            for m in _chunks(lines[0] if lines else "", lines[1:]):
                mm.post_thread(target, m, root) if root else mm.post(target, m)

        ctx.effect("post digest", target, _post, audit="digest.post", detail=text.splitlines()[0][:120] if text else "")
    return {"digest": text, "counts": dict(counts)}


def compose(ctx, units):
    """Текст дайджеста по юнитам → (text, counts). Без доставки — её делает render или команда в чате."""
    counts = Counter(u["bucket"] for u in units)
    you = sum(counts.get(b, 0) for b in ("waiting_author", "stuck", "ready", "no_mr"))
    others = counts.get("waiting_rereview", 0) + counts.get("waiting_review", 0)
    out = [
        f"СТАТУС · {sum(counts.values())} задач/MR     "
        f"🔥 ждут тебя {you} · ⏳ ждут других {others} · "
        f"📝 драфты {counts.get('draft', 0)} · 💤 {counts.get('stale', 0)}"
    ]
    out += [f"⚠ {n}" for n in _DEGRADED.pop(ctx.run_id, [])]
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
                head = f"{tlink(u['key'])}  {u['title'][:58]}"
                if not u["mrs"]:
                    head += f"   {_MARK.get(u['bucket'], '')} без MR"
                out.append(head)
                out += _note_lines(u.get("note", ""))  # статус задачи (сессия) / тикет без MR
                pl = pipeline_line(ctx, u["key"])
                if pl:
                    out.append(pl)
                for r in u["mrs"]:
                    out += _mr_lines(r, with_note=not u.get("from_session"))
            else:
                r = u["mrs"][0]
                out += _mr_lines(r, with_note=not u.get("from_session"))
                if u.get("from_session"):
                    out += _note_lines(u["note"])
    try:  # уборка моих MR: брошенные черновики, без движения, дубли (план, D2)
        from orchestrator.services.facts import cleanup

        tidy = cleanup(ctx.services.gitlab) if ctx.services.gitlab.live else []
    except Exception as e:  # noqa: BLE001 — дайджест без уборки, но не без дайджеста
        ctx.log.info(f"digest: уборка MR не собралась ({type(e).__name__})")
        tidy = []
    if tidy:
        out += ["\n🧹 УБОРКА MR"] + tidy
    try:  # меня упомянули, ответа нет (план, D4)
        from orchestrator.services.integrations.mm_facts import unanswered_mentions

        mm = ctx.services.mattermost
        ment = unanswered_mentions(mm)
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"digest: упоминания не собрались ({type(e).__name__})")
        ment = []
    if ment:
        out += ["\n📣 УПОМЯНУЛИ, ОТВЕТА НЕТ (сутки)"] + ment
    for title, fn in (
        (
            "📦 ВЫПУСТИТЬ ТЕГ (смержено, тега нет)",
            lambda gl: __import__("orchestrator.services.facts", fromlist=["x"]).untagged_merges(gl),
        ),
        (
            "⏳ ЖДУТ ТОЛЬКО АПРУВА",
            lambda gl: __import__("orchestrator.services.facts", fromlist=["x"]).review_waiting(gl),
        ),
    ):
        try:
            lines = fn(ctx.services.gitlab) if ctx.services.gitlab.live else []
        except Exception as e:  # noqa: BLE001
            ctx.log.info(f"digest: {title} не собрался ({type(e).__name__})")
            lines = []
        if lines:
            out += ["\n" + title] + lines
    try:  # гигиена Jira по кэшам (без запросов): статус не по факту, без описания
        from orchestrator.services.facts import jira_hygiene

        tickets = ctx.ledger.get_json("my_tickets", {}).get("tickets") or []
        from orchestrator.services import units as unitstore

        tm = {
            t.get("id")
            or t.get("key"): (unitstore.get(ctx.ledger, t.get("id") or t.get("key"), "mrs").get("mrs") or [])
            for t in tickets
        }
        hyg = jira_hygiene(tickets, tm)
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"digest: гигиена Jira не собралась ({type(e).__name__})")
        hyg = []
    if hyg:
        out += ["\n🗂 JIRA НЕ ПО ФАКТУ"] + hyg
    try:  # шаги до закрытия моих задач и эпиков (care/close_plan, утром до дайджеста)
        from orchestrator.agents.care.tickets.close_plan import digest_lines

        shown = {u["key"] for u in units if _SECTION[u["bucket"]][0] == "you"}  # уже в «ждут тебя» — не повторяем
        close = digest_lines(ctx.ledger, shown)
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"digest: «чтобы закрыть» не собралось ({type(e).__name__})")
        close = []
    if close:
        out += ["\n🎯 ЧТОБЫ ЗАКРЫТЬ (шаги от тебя)"] + close
    try:  # открытые пункты: «к тебе», ожидания других, что делает демон — самые старые первыми (care/open_items)
        from orchestrator.agents.care.tickets.open_items import lines as open_lines

        hang = open_lines(ctx.ledger, 15)
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"digest: «висит» не собралось ({type(e).__name__})")
        hang = []
    if hang:
        out += ["\n⏳ ВИСИТ (дн. · чей ход · что)"] + hang
    mh = model_health(ctx)
    if mh:
        out += ["\n🤖 МОДЕЛЬ ЗА СУТКИ"] + mh
    bad = job_problems(ctx)
    if bad:
        out += ["\n⚠ ДЖОБЫ ЗА СУТКИ (partial / error)"] + bad
    pend = pending_commands(ctx)
    if pend:
        out += ["\n💬 ЖДУТ ТВОЕЙ КОМАНДЫ (боту в чате)"] + pend
    text = "\n".join(out)
    ctx.log.info(out[0])  # в лог — только шапка; полный текст печатает CLI
    return text, counts


digest = registry.pipeline("digest", [Produce(_collect), narrate, render])
