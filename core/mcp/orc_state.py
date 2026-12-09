"""Состояние оркестратора для модели — инструменты orc_status / orc_queue (MCP orcgitlab), только чтение ledger.

Полная картина живёт не в долгой сессии, а в ledger: планы задач, MR, ревью, выводы анализа, вопросы
владельцу, очередь work, прогоны джоб. Чат (и сессии задач) читают её по запросу — «что по ADAS-N?»,
«что ждёт меня?», «чем занят демон?» — фактами, а не по памяти.
"""

from __future__ import annotations

from orchestrator import paths
import os
import sqlite3
from orchestrator.core.ledger import Ledger
from types import SimpleNamespace

from orchestrator.core.services import units
from orchestrator.core.services.units import when as _t  # noqa: E402

_PKG = paths.ROOT


def ledger_path() -> str:
    return os.path.join(os.environ.get("ORC_STATE") or os.path.join(_PKG, "var"), "ledger.sqlite3")


class _RO:
    """Минимум Ledger поверх sqlite только на чтение (демон пишет в тот же файл)."""

    def __init__(self, path: str):
        self.path = path
        self._db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10, check_same_thread=False)
        self._db.row_factory = sqlite3.Row

    def _q(self, sql, args=()):
        return self._db.execute(sql, args).fetchall()

    def get_state(self, key, default=None):
        r = self._q("SELECT val FROM state WHERE key=?", (key,))
        return r[0]["val"] if r else default

    get_json = Ledger.get_json  # тот же разбор, что у Ledger (зовёт self.get_state)

    def done(self, kind, key):
        return bool(self._q("SELECT 1 FROM done WHERE kind=? AND key=?", (kind, key)))

    def states(self, prefix):
        return {r["key"]: r["val"] for r in self._q("SELECT key, val FROM state WHERE key LIKE ?", (prefix + "%",))}


def _mm_link(root: str) -> str:
    base = os.environ.get("ORC_MM_URL", "https://time.e-kama.com/atom").rstrip("/")
    return f"[тред]({base}/pl/{root})"


def _j(led, key) -> dict:
    try:
        return led.get_json(key, {})
    except (ValueError, TypeError):
        return {}


def _worked(led, key: str) -> bool:
    """Демон что-то делал по задаче: план, ревью, анализ, MR или сессия. Нет — в списке так и пишем: статус Jira
    не говорит о работе (04.12: ADAS-55514 в Backlog со всеми влитыми MR — чат ответил «работа не велась»)."""
    if any(units.get(led, key, f) for f in ("plan", "review", "analysis")):
        return True
    return bool((units.get(led, key, "mrs") or {}).get("mrs")) or bool(led.get_state(f"opencode.session.{key}", ""))


def status(ticket: str = "", led=None) -> str:
    from orchestrator.agents.reports.digest import mlink, pending_commands, pipeline_line, tlink

    from orchestrator.core.settings import Settings

    led = led or _RO(ledger_path())
    try:
        from orchestrator.core.services.identity import settings as _settings

        st = _settings()  # с settings.local.yaml (ревью 26.11: рамки автономии без локальных правок)
    except Exception:  # noqa: BLE001 — без настроек — умолчания
        st = None
    # 03.12: без settings в ctx pending_commands падал на ctx.settings (есть var/lessons/*.json) — и весь orc_status
    ctx = SimpleNamespace(ledger=led, settings=st or Settings())
    if not ticket:
        tickets = _j(led, "my_tickets").get("tickets") or []
        if not tickets:  # кэша ещё нет (после старта) — тикеты, о которых демон что-то знает
            keys = units.known(led)
            tickets = [{"id": k, "status": "?", "title": ""} for k in keys]
        out = [f"Мои тикеты ({len(tickets)}, кэш {_t(_j(led, 'my_tickets').get('at'))}):"]
        for t in tickets:
            key = t.get("id") or t.get("key")
            pl = pipeline_line(ctx, key).strip().lstrip("⚙ ").strip()
            if not pl and not _worked(led, key):
                steps = (units.get(led, key, "close") or {}).get("steps")
                pl = "демон по задаче не работал" + ("; есть план до закрытия — orc_status(ticket)" if steps else "")
            out.append(f"- {tlink(key)} [{t.get('status', '')}] {t.get('title', '')[:70]}" + (f" — {pl}" if pl else ""))
        pend = pending_commands(ctx)
        out += ["", "Ждут твоей команды:"] + (pend or ["  нет"])
        from orchestrator.agents.open_items import lines as open_lines

        # «что висит» — раньше отдельная команда чата по регэкспу (до 03.12); теперь модель отвечает отсюда
        out += ["", "Висит (дн. · чей ход · что):"] + (open_lines(led, 30) or ["  ничего"])
        from orchestrator.core import autonomy

        try:
            if st is None:
                raise ValueError("нет настроек")
            out += ["", "Рамки автономии (auto — сам, notify — сам + отчёт, ask — спросить):"] + [
                "  " + ln for ln in autonomy.table(ctx)
            ]
            from orchestrator.agents.shared import capabilities as caps

            out += ["", "Возможности по просьбе (вход: mm — чат, gl — тред MR, step — шаг до закрытия):"] + [
                "  " + ln for ln in caps.table(ctx)
            ]
        except Exception:  # noqa: BLE001 — без настроек — таблица по умолчанию
            out += ["", "Рамки автономии:"] + ["  " + ln for ln in autonomy.table(None)]
        import time

        bad = [
            r
            for r in led._q(
                "SELECT job, status, detail, started FROM runs WHERE status NOT IN ('ok','running') "
                "AND started > ? ORDER BY started DESC LIMIT 5",
                (time.time() - 86400,),
            )
        ]
        if bad:
            out += ["", "Последние сбои джоб:"] + [
                f"  {_t(r['started'])} {r['job']}: {r['status']} {(r['detail'] or '')[:120]}" for r in bad
            ]
        return "\n".join(out)

    if "!" in ticket:  # MR без тикета — единица работы «mr:<id>»: карточка и действия демона
        mid = ticket.strip().removeprefix("mr:")
        out = [f"{mid}:"] + units.render(led, f"mr:{mid}", _mm_link)
        aud = led._q("SELECT at, action, status, detail FROM audit WHERE target = ? ORDER BY at DESC LIMIT 8", (mid,))
        if aud:
            out.append("последние действия демона:")
            out += [f"  {_t(a['at'])} {a['action']} {a['status']} {(a['detail'] or '')[:100]}" for a in aud]
        return "\n".join(out) if len(out) > 1 else f"{mid}: в ledger ничего нет"
    key = ticket.strip().upper()
    from orchestrator.agents.tickets.close_plan import lines as close_lines

    u = units.load(led, key)
    out = [f"{tlink(key)}:"] + close_lines(led, key) + units.render(led, key, _mm_link)
    plan = u["plan"]
    if plan:
        out.append(f"план демона: тип {plan.get('type')}; {(plan.get('deliverable') or '')[:200]}")
        out += [
            f"  {i}. {s.get('repo') or '—'}: {(s.get('title') or s.get('action') or '')[:100]}"
            for i, s in enumerate(plan.get("steps") or [], 1)
        ]
        if plan.get("needs"):
            out.append(f"  ждём: {plan['needs'][:200]}")
    if u["mrs"]:
        out.append(
            f"MR (кэш {_t(units.get(led, key, 'mrs').get('at'))}): "
            + ", ".join(f"{mlink(m)} {m.get('state')}" for m in u["mrs"])
        )
    pl = units.pipeline(u)
    if pl:
        out.append("⚙ " + pl)
    rv = u["review"]
    if rv:
        out.append(
            f"ревью задачи: {'задача на анализ' if rv.get('code_task') is False else 'чисто' if rv.get('done') else 'пробелы'}"
            + (f" — {rv.get('summary', '')[:300]}" if rv.get("summary") else "")
        )
        out += [f"  пробел: «{g['quote'][:80]}» — {g['missing'][:150]}" for g in rv.get("gaps") or []]
    ar = u["analysis"]
    if ar:
        out.append(
            f"выводы анализа: {'полные' if ar.get('complete') else 'неполные'}"
            + (f" — {ar.get('summary', '')[:300]}" if ar.get("summary") else "")
        )
        out += [f"  нет вывода: «{m['quote'][:80]}» — {m['missing'][:150]}" for m in ar.get("missing") or []]
        out += [
            f"  противоречие: #{c['earlier']} ← #{c['later']}: {c['what'][:150]}"
            for c in ar.get("contradictions") or []
        ]
        out += [
            f"  поправлено позже (не мешает закрытию): #{c['earlier']} → #{c['later']}: {c['what'][:150]}"
            for c in ar.get("corrections") or []
        ]
    if led.done("jira_close", key):
        out.append("закрыта джобой jira-close")
    if led.get_state(f"opencode.session.{key}"):
        out.append(f"сессия задачи: {led.get_state(f'opencode.session.{key}')}")
    work = led._q(
        "SELECT id, kind, status, attempts, updated FROM work WHERE key LIKE ? ORDER BY id DESC LIMIT 5", (f"%{key}%",)
    )
    out += [f"work #{w['id']} {w['kind']}: {w['status']} (попыток {w['attempts']}, {_t(w['updated'])})" for w in work]
    aud = led._q(
        "SELECT at, action, status, detail FROM audit WHERE target LIKE ? ORDER BY at DESC LIMIT 8", (f"%{key}%",)
    )
    if aud:
        out.append("последние действия демона:")
        out += [f"  {_t(a['at'])} {a['action']} {a['status']} {(a['detail'] or '')[:100]}" for a in aud]
    return "\n".join(out) if len(out) > 1 else f"{key}: в ledger ничего нет (демон по задаче не работал)"


def queue(led=None) -> str:
    led = led or _RO(ledger_path())
    out = []
    for st in ("running", "queued"):
        rows = led._q("SELECT id, kind, key, attempts, updated FROM work WHERE status=? ORDER BY id", (st,))
        out.append(f"work {st}: {len(rows)}")
        out += [f"  #{r['id']} {r['kind']} {r['key'][:80]} (попыток {r['attempts']}, {_t(r['updated'])})" for r in rows]
    runs = led._q("SELECT job, status, started, finished FROM runs WHERE status='running' ORDER BY started")
    out.append(f"джобы сейчас: " + (", ".join(f"{r['job']} с {_t(r['started'])}" for r in runs) or "нет"))
    import time

    last = led._q(
        "SELECT job, status, MAX(started) AS started, detail FROM runs WHERE started > ? GROUP BY job " "ORDER BY job",
        (time.time() - 3 * 86400,),
    )
    out.append("последний прогон по джобам:")
    out += [
        f"  {r['job']}: {r['status']} {_t(r['started'])}"
        + (f" — {(r['detail'] or '')[:100]}" if r["status"] not in ("ok", "running") else "")
        for r in last
    ]
    return "\n".join(out)
