"""close — мои тикеты Jira: все MR задачи смержены → комментарий «что сделано, MR смержены, закрываю» и перевод.

Прогресс задачи — в коде, не у модели (кросс-репо: заехать должны несколько MR):
- задача демона (план в ledger `task.<тикет>.plan`) — ожидаемый набор = репы шагов правки; готово, когда
  в каждой ожидаемой репе есть смерженный MR и по ключу нет открытых → закрываем сами (jira_close.auto);
- задача руками (плана нет) — набор неизвестен: MR, который ещё не открыт, коду не виден. «Все найденные
  смержены, открытых нет» → вопрос в канал «закрыть?» (раз на набор MR) с подсказкой модели — не видно ли
  по описанию тикета работы без MR; закрытие — командой в чате «@qwen закрой ADAS-N» (agents/inbox/mm.py).
Прогресс «смержено k из n, ждём …» — в отчёт джобы при каждом изменении набора.
С ревью задачи (task_review.enabled) закрываем только после её чистого ревью на этом наборе MR; summary ревью —
«что сделано» в комментарии, подсказка модели к вопросу не нужна (ревью уже сверило с тикетом).
"""

from __future__ import annotations

import re

from orchestrator.services import units
from orchestrator.core import ForEach, Produce, registry
from orchestrator.agents import prompts
from orchestrator.agents.care.tickets import task_review
from orchestrator.agents.care.tickets.ticket_mrs import all_mrs, my_tickets

_DONE_STATES = ("merged",)
_OPEN_STATES = ("opened", "locked")
TICKET_RE = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")


def expected_repos(ctx, key: str) -> list[str]:
    """Репы шагов правки из плана задачи демона ([] — плана нет или задача-анализ)."""
    return units.load(ctx.ledger, key)["expected_repos"]


def progress(ctx, key: str, cached: bool = True) -> dict:
    """Состояние задачи по MR: merged/open/closed (списки MR), expected (репы плана), missing (репы плана
    без смерженного MR), ready — можно закрывать, daemon — задача демона (известен ожидаемый набор)."""
    mrs = all_mrs(ctx, key) if cached else (ctx.services.gitlab.mrs_for_ticket(key, state="all") or [])
    merged = [m for m in mrs if m.get("state") in _DONE_STATES]
    opened = [m for m in mrs if m.get("state") in _OPEN_STATES]
    closed = [m for m in mrs if m not in merged and m not in opened]
    expected = expected_repos(ctx, key)
    have = {m.get("project") for m in merged}
    missing = [r for r in expected if r not in have]
    return {
        "key": key,
        "merged": merged,
        "open": opened,
        "closed": closed,
        "expected": expected,
        "missing": missing,
        "daemon": bool(expected),
        "ready": bool(merged) and not opened and not missing,
    }


def _ref(m: dict) -> str:
    return m.get("id") or f"{m.get('project', '')}!{m.get('iid', '')}"


def _jira_link(m: dict) -> str:
    ref = _ref(m).rsplit("/", 1)[-1]
    return f"[{ref}|{m['web_url']}]" if m.get("web_url") else ref


def _md_link(m: dict) -> str:
    ref = _ref(m).rsplit("/", 1)[-1]
    return f"[{ref}]({m['web_url']})" if m.get("web_url") else ref


def close_comment(ctx, key: str, st: dict) -> str:
    """«Что сделано» — по заголовкам MR (и итогу плана задачи демона), MR смержены, закрываю."""
    plan = units.get(ctx.ledger, key, "plan")
    rv = _review(ctx, key, st)  # «что сделано» — summary чистого ревью задачи этого набора MR, иначе итог плана
    head = ((rv or {}).get("summary") or plan.get("deliverable") or "").strip()
    lead = re.compile(rf"^{re.escape(key)}\s*[:—-]\s*")  # ключ в заголовке MR — в тикете лишний
    mrs = "\n".join(f"- {_jira_link(m)} — {lead.sub('', m.get('title', ''))}" for m in st["merged"])
    return prompts.render("jira_close.comment", done=(f"{head}\n\n" if head else ""), mrs=mrs).strip()


def _review(ctx, key: str, st: dict) -> dict | None:
    """Ревью задачи (task_review) именно этого набора смерженных MR; None — не было или набор другой."""
    rv = task_review.state(ctx, key)
    return rv if rv and rv.get("sig") == task_review.signature(st["merged"]) else None


def close(ctx, key: str, st: dict, *, by: str) -> str:
    """Перевод + комментарий одним запросом. → статус, куда перевели ('' — dry). by — кто решил (лог/аудит)."""
    target = ctx.settings.get("jira_close.status", "Готово")
    comment = close_comment(ctx, key, st)
    if ctx.dry_run:
        ctx.log.info(f"[dry] {key} → {target}:\n{comment}")
    got = ctx.effect(
        f"close jira ({by})",
        key,
        lambda: ctx.services.jira.transition(key, target, comment=comment) or target,
        audit="jira.close",
        mark=("jira_close", key),
        detail=f"{by}: {', '.join(_ref(m) for m in st['merged'])}",
    )
    return got or ""


def _hint(ctx, key: str, st: dict) -> str:
    """Подсказка модели к вопросу «закрыть?»: не видно ли по описанию тикета работы без MR. Не решение."""
    if not ctx.settings.get("jira_close.hint", True):
        return ""
    try:
        tk = ctx.services.jira.issue(key) if hasattr(ctx.services.jira, "issue") else {}
        prompt = prompts.render(
            "jira_close.hint",
            ticket=key,
            summary=tk.get("summary", ""),
            description=str(tk.get("description") or "")[:6000],
            mrs="\n".join(f"- {_ref(m)} — {m.get('title', '')}" for m in st["merged"]),
        )
        text = (ctx.services.opencode.ask(prompt, timeout=300) or "").strip()
    except Exception as e:  # noqa: BLE001 — без подсказки вопрос всё равно уходит
        ctx.log.info(f"jira_close {key}: подсказка не вышла ({type(e).__name__})")
        return ""
    return "" if text.upper().startswith("OK") else text.splitlines()[0][:300]


@registry.agent("jira_close.select")
def select(ctx, _p):
    """Мои незакрытые тикеты, ещё не закрытые этой джобой."""
    try:
        tickets = my_tickets(ctx) or []
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"jira_close: Jira недоступна ({type(e).__name__}) — пропуск")
        return []
    return [
        t.get("id") or t.get("key")
        for t in tickets
        if (t.get("id") or t.get("key")) and not ctx.ledger.done("jira_close", t.get("id") or t.get("key"))
    ]


def aw_blockers(ctx, key: str) -> list[str]:
    """Открытые пункты AW-миграции задачи (гейт ADAS-52330, разбор заезда по чек-листу) — закрывать рано."""
    from orchestrator.agents.care.tickets import open_items

    return [
        p["what"]
        for p in open_items.open_list(ctx.ledger, key)
        if p["kind"] in ("aw_formula", "aw_gate", "ride_check", "aw_legacy_rm")
    ]


@registry.agent("jira_close.one")  # 27.11 (ревью): декоратор стоял на aw_blockers — `orc run jira_close.one` не закрывал
def one(ctx, key: str):
    st = progress(ctx, key)
    if not st["merged"]:
        return None  # ни одного смерженного MR — задача ещё не в работе по коду (или без кода)
    sig = ",".join(sorted(_ref(m) for m in st["merged"])) + "|" + ",".join(sorted(_ref(m) for m in st["open"]))
    if not st["ready"]:
        if st["daemon"]:
            done = len(st["expected"]) - len(st["missing"])
            wait = [_md_link(m) for m in st["open"]] + [
                f"{r.rsplit('/', 1)[-1]} (MR нет)"
                for r in st["missing"]
                if not any(m.get("project") == r for m in st["open"])
            ]
            ctx.report(
                key,
                f"смержено {done} из {len(st['expected'])}, ждём: {', '.join(wait)}",
                once=f"jira_close.progress:{key}:{sig}",
            )
        return {
            "ticket": key,
            "ready": False,
            "merged": len(st["merged"]),
            "open": len(st["open"]),
            "missing": st["missing"],
        }
    reviewed = False
    if task_review.enabled(ctx):  # закрываем только после чистого ревью задачи на этом наборе MR
        rv = _review(ctx, key, st)
        if rv is None:
            ctx.log.info(f"jira_close {key}: всё смержено — жду ревью задачи на этом наборе MR")
            return {"ticket": key, "ready": True, "waiting_review": True}
        if rv.get("code_task") is False:  # анализ: MR вспомогательные — по ним задачу не закрываем
            ctx.log.info(f"jira_close {key}: задача на анализ — по смерженным MR не закрываю")
            return {"ticket": key, "ready": True, "analysis": True}
        if not rv.get("done"):  # пробелы ревью уже ушли в канал / в work
            return {"ticket": key, "ready": True, "review_gaps": len(rv.get("gaps") or [])}
        reviewed = True
    aw_open = aw_blockers(ctx, key)
    if aw_open:  # AW-миграция: не закрываем, пока гейт ADAS-52330 красный или заезд не разобран
        ctx.log.info(f"jira_close {key}: всё смержено, но открыто: {'; '.join(aw_open)}")
        return {"ticket": key, "ready": True, "aw_open": aw_open}
    from orchestrator.core import autonomy

    # набор MR известен (план демона) или сверен с тикетом (чистое ревью задачи) — закрываем по рамке close_ticket
    if (
        (st["daemon"] or reviewed)
        and autonomy.mode(ctx, "close_ticket") in ("auto", "notify")
        and ctx.settings.get("jira_close.auto", True)
    ):
        got = close(ctx, key, st, by="план задачи" if st["daemon"] else "ревью задачи чистое: все MR смержены")
        if got:
            ctx.report(key, f"закрыта ({got}): смержены {', '.join(_md_link(m) for m in st['merged'])}")
        return {"ticket": key, "ready": True, "closed": bool(got)}
    once = f"jira_close.ask:{key}:{sig}"
    if ctx.ledger.done("notify", once) or once in (getattr(ctx, "once_keys", None) or []):
        return {"ticket": key, "ready": True, "asked": True}
    hint = "" if task_review.enabled(ctx) else _hint(ctx, key, st)  # ревью задачи уже сверило с тикетом
    ctx.report(
        key,
        f"все MR смержены ({', '.join(_md_link(m) for m in st['merged'])}), открытых нет — закрыть? "
        f"команда боту: `закрой {key}`" + (f"\n  ⚠ {hint}" if hint else ""),
        once=once,
    )
    return {"ticket": key, "ready": True, "asked": True}


def close_by_command(ctx, key: str) -> str:
    """«@qwen закрой ADAS-N» из чата → ответ в тред. Открытый MR по ключу — не закрываем (свежий поиск, без кэша)."""
    st = progress(ctx, key, cached=False)
    if st["open"]:
        return f"{key}: не закрываю — открыты {', '.join(_md_link(m) for m in st['open'])}"
    if not st["merged"]:
        return f"{key}: не закрываю — смерженных MR по ключу нет"
    try:
        got = close(ctx, key, st, by="команда в чате")
    except Exception as e:  # noqa: BLE001 — переход недоступен из текущего статуса и т.п.
        return f"{key}: не закрылась — {type(e).__name__}: {str(e)[:300]}"
    return f"{key}: закрыта ({got}), в тикете комментарий со списком MR" if got else f"{key}: dry — не закрываю"


@registry.agent("jira_close.report")
def report(ctx, results):
    results = [r for r in results if r]
    closed = sum(1 for r in results if r.get("closed"))
    ctx.log.info(
        f"jira_close: тикетов с MR={len(results)} закрыто={closed} "
        f"спрошено={sum(1 for r in results if r.get('asked'))}"
    )
    return {"tickets": len(results), "closed": closed, "details": results}


jira_close = registry.pipeline(
    "jira_close",
    [Produce(lambda ctx: None), select, ForEach(one, on_error="collect"), report],
)
