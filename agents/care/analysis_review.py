"""analysis_review — задачи на анализ: есть ли в тикете вывод по каждому пункту «Результат» и не противоречат
ли выводы друг другу.

Для задачи на анализ «MR смержены» — не «готово» (ADAS-54609: смержен вспомогательный MR логирования, а
вердиктов нет). Готово — когда в моих комментариях есть вывод по каждому пункту результата, с цифрами и
бэгом/окном. И второе: новый вывод может опровергать прошлый (ADAS-54813: «задержка 400–480 мс в
регуляторе» оказалась ошибкой знака) — такое надо видеть, а не оставлять в тикете молча.

- очередь: мои тикеты на анализ — план демона type=analysis или ревью задачи сказало code_task=false;
  повтор — только при новых моих комментариях (ключ — их id);
- ход: свежая сессия orc-reader, описание тикета + мои комментарии по порядку → {complete, items, contradictions};
- код проверяет: цитата пункта есть в тикете дословно, ссылки #n на комментарии существуют;
- всё есть и противоречий нет → в канал «перевести в In Review?» (команда «@qwen в ревью ADAS-N»);
  чего-то нет → в канал, что именно, и команда «@qwen продолжи ADAS-N: …» (сам в тикет не пишем);
  противоречие → «❗ к тебе»: какой комментарий что опровергает.
"""

from __future__ import annotations

import hashlib
import json
import re

from ...core import ForEach, Limit, Produce, registry
from ...core.errors import SkipItem
from ...services import identity
from .. import prompts, work
from ..taskctx import READER, engine
from . import task_review
from .ticket_mrs import my_tickets


def _state(ctx, key: str) -> dict:
    try:
        return json.loads(ctx.ledger.get_state(f"analysis_review.{key}", "") or "{}")
    except ValueError:
        return {}


_ANALYSIS_TITLE = re.compile(r"(?i)^\s*(анализ|разбор|расследование|исследование|проверить по бэгам)\b")
_ANALYSIS_BODY = re.compile(r"(?im)^\s*(h\d\.\s*)?(результат|вердикт)\b.*$|вердикт по\b")


def is_analysis(ctx, key: str, ticket: dict | None = None) -> bool:
    """Задача на анализ: план демона type=analysis, ревью задачи code_task=false — или, для задачи руками без
    плана и MR, по тексту тикета: заголовок «Анализ/Разбор/Расследование…» или раздел «Результат»/«Вердикт»
    в описании (ADAS-54609: «Анализ осцилляций DA…», «Результат — Вердикт по А…»)."""
    try:
        plan = json.loads(ctx.ledger.get_state(f"task.{key}.plan", "") or "{}")
    except ValueError:
        plan = {}
    if plan.get("type") == "analysis" or task_review.state(ctx, key).get("code_task") is False:
        return True
    if plan.get("type") or task_review.state(ctx, key).get("code_task") is True:
        return False  # тип уже определён планом или ревью — текст не перебивает
    if not ticket:
        return False
    title = ticket.get("title") or ticket.get("summary") or ""
    body = " ".join(m.get("text") or "" for m in ticket.get("messages") or []) or ticket.get("description") or ""
    return bool(_ANALYSIS_TITLE.search(title) or _ANALYSIS_BODY.search(body))


def awaiting_owner(ctx, key: str) -> bool:
    """План задачи без шагов, но с «нужно от владельца» — задача ждёт уточнений, а не выводов: проверять
    «есть ли вывод по пунктам результата» рано (ADAS-52487 — шум «вывода ещё нет» до ответа владельца).
    Ответ владельца в тикете → jira-comments продолжит задачу → новый план без needs."""
    try:
        plan = json.loads(ctx.ledger.get_state(f"task.{key}.plan", "") or "{}")
    except ValueError:
        return False
    return bool(plan.get("needs")) and not plan.get("steps")


def _mine(ctx, key: str) -> list[dict]:
    me = identity.login()
    return [c for c in ctx.services.jira.comments_full(key) or [] if not me or c.get("login") == me]


@registry.agent("analysis_review.select")
def select(ctx, _p):
    if not task_review.enabled(ctx):
        return []
    try:
        tickets = my_tickets(ctx) or []
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"analysis_review: Jira недоступна ({type(e).__name__}) — пропуск")
        return []
    out = []
    for t in tickets:
        key = t.get("id") or t.get("key")
        if not key or not is_analysis(ctx, key, t) or awaiting_owner(ctx, key):
            continue
        mine = _mine(ctx, key)
        if not mine:
            continue
        sig = hashlib.sha1(" ".join(str(c.get("id")) for c in mine).encode()).hexdigest()[:16]
        if _state(ctx, key).get("sig") != sig:
            out.append({"key": key, "title": t.get("title", ""), "comments": mine, "sig": sig})
    ctx.log.info(f"analysis_review: к проверке {len(out)}")
    return out


def verify(data: dict, ticket_text: str, n_comments: int) -> tuple[list[dict], list[dict]]:
    """→ (пункты результата без вывода, противоречия): пункт — с дословной цитатой из тикета, противоречие —
    со ссылками на существующие комментарии (#1..#n), более поздний опровергает более ранний."""
    body = task_review._norm(ticket_text)
    missing = []
    for it in data.get("items") or []:
        if not isinstance(it, dict) or str(it.get("status")) != "missing":
            continue
        q = task_review._norm(it.get("quote", ""))
        if len(q) >= 12 and q in body:
            missing.append({"quote": str(it["quote"]).strip(), "missing": str(it.get("missing") or "").strip()})
    contra = []
    for c in data.get("contradictions") or []:
        try:
            a, b = int(str(c.get("earlier")).lstrip("#")), int(str(c.get("later")).lstrip("#"))
        except (TypeError, ValueError, AttributeError):
            continue
        if 1 <= a < b <= n_comments and str(c.get("what") or "").strip():
            contra.append({"earlier": a, "later": b, "what": str(c["what"]).strip()})
    return missing, contra


@registry.agent("analysis_review.one")
def review_one(ctx, item: dict):
    key, comments = item["key"], item["comments"]
    jira = ctx.services.jira
    tk = jira.issue(key) if hasattr(jira, "issue") else {}
    ticket_text = f"{tk.get('summary') or item.get('title', '')}\n\n{tk.get('description') or ''}".strip()
    cap = int(ctx.settings.get("task_review.max_comment_chars", 8000))
    rendered = "\n\n".join(f"#{n} ({c.get('at', '')}):\n{(c.get('body') or '').strip()[:cap]}"
                           for n, c in enumerate(comments, 1))
    prompt = prompts.render("task_review.verdict", ticket=key, ticket_text=ticket_text[:20000], comments=rendered)
    data, _ = work.turn(ctx, engine(ctx, "task_review"), prompt, "", READER, "analysisreview")
    if not isinstance(data, dict) or "complete" not in data:
        raise SkipItem(f"{key}: ответ проверки выводов не разобран — повторю")
    missing, contra = verify(data, ticket_text, len(comments))
    complete = bool(data.get("complete")) and not missing
    if not ctx.dry_run:
        ctx.ledger.set_state(f"analysis_review.{key}", json.dumps(
            {"sig": item["sig"], "complete": complete, "missing": missing, "contradictions": contra,
             "summary": str(data.get("summary") or "")[:1500]}, ensure_ascii=False))
    once = f"analysis_review:{key}:{item['sig']}"
    for c in contra:
        ctx.report(key, f"❗ к тебе: вывод в комментарии #{c['earlier']} опровергается комментарием #{c['later']}: "
                        f"{c['what'][:300]} — поправь прошлый вывод в тикете", once=f"{once}:c{c['earlier']}-{c['later']}")
    if missing:
        what = "; ".join(f"«{m['quote'][:80]}» — {m['missing'][:120]}" for m in missing)
        ctx.report(key, f"анализ: вывода ещё нет — {what}. Доделать — команда боту: `продолжи {key}: <что>`", once=f"{once}:m")
    elif complete and not contra:
        ctx.report(key, f"анализ: выводы по всем пунктам результата есть — перевести в In Review? "
                        f"команда боту: `в ревью {key}`", once=f"{once}:ok")
    ctx.log.info(f"analysis_review {key}: {'выводы полные' if complete else f'нет вывода {len(missing)}'}, "
                 f"противоречий {len(contra)}")
    return {"ticket": key, "complete": complete, "missing": len(missing), "contradictions": len(contra)}


def review_by_command(ctx, key: str) -> str:
    """«@qwen в ревью ADAS-N» → перевод в In Review (jira_close.review_status) с коротким комментарием."""
    target = ctx.settings.get("jira_close.review_status", "In Review")
    summary = (_state(ctx, key).get("summary") or "").strip()
    body = prompts.render("task_review.to_review", summary=(f"{summary}\n\n" if summary else "")).strip()
    if not ctx.acting("jira to review", key):
        return f"{key}: dry — не перевожу"
    try:
        got = ctx.services.jira.transition(key, target, comment=body)
    except Exception as e:  # noqa: BLE001
        return f"{key}: не перевелась — {type(e).__name__}: {str(e)[:300]}"
    ctx.ledger.audit("jira.to_review", key, "ok", "команда в чате", run_id=ctx.run_id)
    return f"{key}: переведена в {got or target}"


@registry.agent("analysis_review.report")
def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"analysis_review готово: тикетов={len(results)} полных={sum(1 for r in results if r['complete'])}")
    return {"tickets": len(results), "details": results}


analysis_review = registry.pipeline(
    "analysis_review",
    [
        Produce(lambda ctx: None),
        select,
        Limit(lambda ctx: ctx.settings.get("task_review.max_per_run", 2)),
        ForEach(review_one, on_error="collect"),
        report,
    ],
)
