"""close_plan — что конкретно сделать, чтобы закрыть мои задачи и эпики (docs/assistant_plan.md, раздел «Закрытие»).

Рутина владельца: держать в голове, что мешает закрыть каждую задачу. Джоба раз в день (до дайджеста) строит по
каждой моей открытой задаче шаги до закрытия с исполнителем — я / демон / другие:
- по MR (сигналы GitLab): draft, конфликт, красный CI (у всех — не наш), открытые треды, нет ревьюера, нет апрува,
  готов — влить; всё влито, а тикет не закрыт — перевести;
- по состоянию задачи в ledger: ждём (task.<KEY>.wait), пробелы ревью задачи, неполные выводы анализа, Need Info;
- задача без MR и без плана — ход модели по описанию и карточке: следующий конкретный шаг (кеш до изменения тикета).
Эпик (мой или моих задач): прогресс детей и что мешает закрыть — открытые дети с их первым шагом / исполнителем.
Итог — state close.<KEY>: orc_status («до закрытия»), дайджест (раздел «🎯 ЧТОБЫ ЗАКРЫТЬ», только мои шаги).
"""

from __future__ import annotations

import hashlib
import json
import re
import os
import time

from orchestrator.core import ForEach, Produce, registry
from orchestrator.services import units
from orchestrator.agents import prompts
from orchestrator.agents.taskctx import READER, engine, workspace

ME, DAEMON, OTHERS = "я", "демон", "другие"
MY_OPEN = "assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC"


@registry.agent("close_plan.select")
def select(ctx, _p):
    """Мои открытые задачи + эпики (мои и эпики моих задач)."""
    jira = ctx.services.jira
    rows = jira.search(MY_OPEN, limit=50)
    tasks = [r for r in rows if r.get("type") != "Epic"]
    epics = {r["key"]: r for r in rows if r.get("type") == "Epic"}
    for e in epics.values():
        e["mine"] = True
    foreign = sorted({t["epic"] for t in tasks if t.get("epic") and t["epic"] not in epics})
    if foreign:  # эпики моих задач, не мои: заголовок и статус — одним запросом; в шагах — только мои задачи
        try:
            rows_e = {r["key"]: r for r in jira.search(f"key in ({', '.join(foreign)})", limit=len(foreign))}
        except Exception:  # noqa: BLE001
            rows_e = {}
        for k in foreign:
            epics[k] = {"type": "Epic", "summary": "", "status": "", **rows_e.get(k, {}), "key": k, "mine": False}
    ctx.log.info(f"close_plan: задач {len(tasks)}, эпиков {len(epics)}")
    live = {t["key"] for t in tasks} | set(epics)
    for k in units.scan(ctx.ledger, "close"):  # закрыты / сняты с меня — их шаги больше не мои
        if k not in live:
            units.put(ctx.ledger, k, "close", None, dry=ctx.dry_run)
            units.put(ctx.ledger, k, "close_model", None, dry=ctx.dry_run)
    return [{"kind": "task", **t} for t in tasks] + [{"kind": "epic", **e} for e in epics.values()]


def mr_steps(ctx, key: str) -> tuple[list[dict], int]:
    """Шаги по MR задачи (открытые) → (шаги, сколько MR открыто)."""
    gl = ctx.services.gitlab
    try:
        mrs = [m for m in gl.mrs_for_ticket(key)]
    except Exception:  # noqa: BLE001
        return [], 0
    steps = []
    for m in mrs:
        try:
            full = gl.get_mr(m["id"])
            sig = gl.mr_signals(full)
        except Exception:  # noqa: BLE001
            continue
        short = m["id"].rsplit("/", 1)[-1]
        ref = f"[{short}]({full.get('web_url', '')})" if full.get("web_url") else short
        failed_common = sig.get("ci") == "failed" and _is_common(ctx, gl, full)
        if sig.get("draft"):
            steps.append({"who": ME, "what": f"{ref}: снять draft, когда готов"})
        if sig.get("has_conflicts"):
            steps.append({"who": DAEMON, "what": f"{ref}: конфликт с target — ребейз (fix-pipeline)"})
        if sig.get("ci") == "failed":
            steps.append(
                {
                    "who": OTHERS if failed_common else DAEMON,
                    "what": f"{ref}: CI красный"
                    + (
                        " — падает у всех, ждём починки теста/стенда"
                        if failed_common
                        else " — fix-pipeline чинит; не вышло — к тебе"
                    ),
                }
            )
        if sig.get("unresolved", 0) > 0:
            steps.append(
                {
                    "who": OTHERS if sig.get("last_by_me") else DAEMON,
                    "what": f"{ref}: открытых тредов {sig['unresolved']} — "
                    + ("ждём ответа ревьюера" if sig.get("last_by_me") else "ответить на ревью"),
                }
            )
        if not sig.get("draft") and sig.get("reviewers", 0) == 0 and sig.get("approved", 0) == 0:
            steps.append({"who": ME, "what": f"{ref}: назначить ревьюера"})
        need = max(1, int(sig.get("approvals_required", 1) or 1))
        if sig.get("reviewers", 0) and sig.get("approved", 0) < need and not sig.get("unresolved"):
            steps.append(
                {
                    "who": OTHERS,
                    "what": f"{ref}: ждём апрув ({sig.get('approved', 0)}/{need})"
                    + (
                        f", без движения {sig['updated_days']} дн — напомнить"
                        if sig.get("updated_days", 0) >= 2
                        else ""
                    ),
                }
            )
        if (
            not sig.get("draft")
            and sig.get("approved", 0) >= need
            and sig.get("ci") in ("success", "passed")
            and not sig.get("unresolved")
            and not sig.get("has_conflicts")
        ):
            steps.append({"who": ME, "what": f"{ref}: готов — влить"})
    return steps, len(mrs)


def _is_common(ctx, gl, mr: dict) -> bool:
    """Красные джобы MR падают и в других MR проекта (снимок care/scenarios.failing_elsewhere)."""
    from orchestrator.agents.care.mr.scenarios import failing_elsewhere

    try:
        names = (gl.ci(mr["id"]) or {}).get("failed") or []
        hits = failing_elsewhere(ctx, gl, mr, names)
    except Exception:  # noqa: BLE001
        return False
    return any(len(refs) >= int(ctx.settings.get("scenarios.common_min", 2)) for refs in hits.values())


def state_steps(ctx, t: dict, n_mrs: int) -> list[dict]:
    """Шаги по состоянию задачи в ledger и Jira (без запросов к модели)."""
    key, st = t["key"], (t.get("status") or "").lower()
    steps = []
    if (
        "need info" in st
    ):  # что делать по комментариям — решает jira_comments (ответ / работа / к тебе → открытые пункты)
        steps.append({"who": ME, "what": "Need Info — ответить на вопрос в тикете или вернуть в работу"})
    from orchestrator.agents.care.tickets import open_items

    pre = open_items.steps(ctx.ledger, key, float(ctx.settings.get("prereqs.nudge_days", 2)))
    steps += pre
    wait = units.wait(ctx.ledger, key)
    if wait and not pre:
        steps.append({"who": OTHERS, "what": f"ждём: {wait[:150]}"})
    u = units.load(ctx.ledger, key)
    if not n_mrs and u["open_mrs"]:  # кэш MR тикета отстал (последний MR влит после записи кэша) — обновить
        from orchestrator.agents.care.tickets.ticket_mrs import all_mrs

        all_mrs(ctx, key, fresh=True)
        u = units.load(ctx.ledger, key)
    for g in (u["review"].get("gaps") or [])[:3]:
        steps.append({"who": DAEMON, "what": f"пробел по тикету: {str(g.get('missing') or '')[:150]}"})
    for m in (u["analysis"].get("missing") or [])[:3]:
        miss = str(m.get("missing") or "")[:150]
        if _BY_DATA.search(miss):  # вывод добывается реплеем / бегами / прогоном — это делает демон (ADAS-52487)
            steps.append(
                {
                    "who": DAEMON,
                    "what": f"нет вывода анализа: {miss}",
                    "auto": True,
                    "task": f"дополни вывод анализа по пункту «{miss}»: посчитай на данных (реплей / беги / "
                    "прогон), цифры и бэг+окно — комментарием в тикет",
                }
            )
        else:
            steps.append({"who": ME, "what": f"нет вывода анализа: {miss}"})
    if not n_mrs and units.can_close_by_mrs(u):  # анализ закрывают выводы, не MR (units.analysis_open)
        steps.append(
            {
                "who": ME,
                "what": f"все MR влиты ({len(u['merged_mrs'])}) — перевести тикет в Done"
                + (" (jira-close спросит)" if "review" in st else ""),
            }
        )
    plan = u["plan"]
    closed = u.get("closed_mrs") or []
    if not n_mrs and not u["merged_mrs"] and closed:
        # 26.11 ADAS-55324: я закрыл !2949 — «MR нет» считалось поводом сделать задачу заново, демон через 9 минут
        # взял шаг и собрался заводить новый MR вместо закрытого. Закрытый без влития MR — решение человека
        steps.append(
            {
                "who": ME,
                "what": f"MR закрыт без влития ({', '.join(str(m.get('id') or m.get('iid') or '?') for m in closed[:3])})"
                " — делать задачу заново или закрыть тикет",
            }
        )
    elif not n_mrs and not u["merged_mrs"] and plan and not u["is_analysis"] and plan.get("steps") and u.get("wait"):
        # 26.11 ADAS-55322: прогон задачи кончился «ждём: …» (данные заездов, решения ревью) — MR нет, и шаг «план
        # есть, MR нет» брался демоном каждое утро заново: тот же вывод «ждём», комментарий в Jira; остановка
        # владельцем не держалась (у шага новый id). Ждущая задача — мой шаг; дальше — ответ в тикете (jira_comments)
        steps.append({"who": ME, "what": f"задача ждёт: {u['wait'][:180]}"})
    elif not n_mrs and not u["merged_mrs"] and plan and not u["is_analysis"] and plan.get("steps"):
        steps.append(
            {
                "who": DAEMON,
                "what": f"план есть ({len(plan['steps'])} шагов), MR нет",
                "auto": True,
                "task": "сделай задачу по своему плану: правки и MR по репам",
            }
        )
    return steps


_BY_DATA = re.compile(r"реплей|replay|бег|бэг|прогон|цифр|сравнен|метрик|потактов|окн[оа]", re.I)


def model_step(ctx, t: dict) -> list[dict]:
    """Задача без MR и без плана: следующий конкретный шаг — ход модели по описанию и карточке (кеш до правки тикета)."""
    sig = hashlib.sha1(f"{t.get('status')}|{t.get('updated')}|{t.get('summary')}".encode()).hexdigest()[:12]
    cache = units.get(ctx.ledger, t["key"], "close_model")
    if cache.get("sig") == sig:
        return cache.get("steps") or []
    day = time.strftime("%Y%m%d")
    budget = (lambda raw: raw if isinstance(raw, dict) and raw.get("day") == day else {"day": day, "n": 0})(
        _json(ctx.ledger.get_state("close_plan.model_calls", "") or "{}")
    )
    if budget["n"] >= int(ctx.settings.get("close_plan.model_per_day", 12)):  # и утренний прогон, и события — за сутки
        return cache.get("steps") or []
    if not ctx.dry_run:
        ctx.ledger.set_state("close_plan.model_calls", json.dumps({"day": day, "n": budget["n"] + 1}))
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    data, _ = engine(ctx, "close_plan").run_json(
        prompts.render(
            "close_plan.next",
            key=t["key"],
            title=t.get("summary", ""),
            status=t.get("status", ""),
            desc=(t.get("description") or "(пусто)")[:3000],
            card=units.hint(ctx.ledger, t["key"]) or "(пусто)",
        ),
        cwd=workspace(ctx),
        agent=READER,
        stream_path=os.path.join(tracedir, f"oc-close-{ctx.run_id}.jsonl"),
    )
    steps = []
    for s in (data or {}).get("steps") or [] if isinstance(data, dict) else []:
        who = s.get("who") if s.get("who") in (ME, DAEMON, OTHERS) else ME
        if str(s.get("what") or "").strip():
            full = " ".join(str(s["what"]).split())
            what = full[:200]  # для карточки; задание демону — целиком (26.11: «…фиксировать фактическую » — обрезок)
            steps.append({"who": who, "what": what, **({"auto": True, "task": full[:2000]} if who == DAEMON else {})})
    steps = steps[:3]
    units.put(ctx.ledger, t["key"], "close_model", {"sig": sig, "steps": steps}, dry=ctx.dry_run)
    return steps


@registry.agent("close_plan.one")
def one(ctx, t: dict) -> dict:
    if t["kind"] == "epic":
        return epic(ctx, t)
    steps, n_mrs = mr_steps(ctx, t["key"])
    steps += state_steps(ctx, t, n_mrs)
    if not steps and not n_mrs:
        steps = model_step(ctx, t)
    out = {
        "key": t["key"],
        "kind": "task",
        "title": t.get("summary", ""),
        "status": t.get("status", ""),
        "epic": t.get("epic", ""),
        "steps": steps,
        "at": time.time(),
    }
    units.put(ctx.ledger, t["key"], "close", out, dry=ctx.dry_run)
    if not ctx.dry_run:
        from orchestrator.agents.care.tickets import open_items

        open_items.sync_steps(ctx, t["key"], steps)  # шаги — открытые пункты: возраст, напоминания, демон делает свои
    return out


def epic(ctx, e: dict) -> dict:
    """Эпик: прогресс детей и открытые дети с первым шагом (мои — из их close.<KEY>, чужие — исполнитель/статус)."""
    jira = ctx.services.jira
    try:
        kids = jira.search(f'"Epic Link" = {e["key"]}', limit=100)
    except Exception:  # noqa: BLE001
        kids = []
    done = [k for k in kids if k.get("status_category") == "done"]
    open_ = [k for k in kids if k.get("status_category") != "done"]
    steps = []
    if not e.get("mine"):  # эпик моих задач, не мой: прогресс и мои задачи, чужие — не мои шаги
        open_ = [k for k in open_ if units.get(ctx.ledger, k["key"], "close")]
    for k in open_:
        mine = units.get(ctx.ledger, k["key"], "close")
        first = (mine.get("steps") or [{}])[0] if mine else {}
        if mine and not first:
            continue  # моя задача, шагов сейчас нет — не «ждём других»
        if first:
            steps.append(
                {
                    "who": first.get("who", ME),
                    "what": f"{k['key']} [{k.get('status', '')}]: {first.get('what', '')}"[:220],
                }
            )
        else:  # не моя задача (мои уже посчитаны — эпики идут после задач)
            steps.append(
                {
                    "who": OTHERS if k.get("assignee") else ME,
                    "what": f"{k['key']} [{k.get('status', '')}] у {k.get('assignee') or 'никого — назначить'}: "
                    f"{k.get('summary', '')[:80]}",
                }
            )
    out = {
        "key": e["key"],
        "kind": "epic",
        "title": e.get("summary", ""),
        "status": e.get("status", ""),
        "progress": [len(done), len(kids)],
        "steps": steps,
        "at": time.time(),
        "mine": bool(e.get("mine")),
    }
    if kids and len(done) == len(kids) and e.get("mine"):
        own, n_own = mr_steps(ctx, e["key"])  # у самого эпика могут быть MR (ADAS-52380: adcu!2841 ещё открыт)
        out["steps"] = own or ([] if n_own else [{"who": ME, "what": "все задачи эпика закрыты — закрыть эпик"}])
    units.put(ctx.ledger, e["key"], "close", out, dry=ctx.dry_run)
    return out


@registry.agent("close_plan.report")
def report(ctx, results):
    results = [r for r in results if isinstance(r, dict)]
    mine = sum(1 for r in results for s in r.get("steps") or [] if s["who"] == ME)
    ctx.log.info(f"close_plan готово: задач/эпиков {len(results)}, моих шагов {mine}")
    return {"units": len(results), "my_steps": mine}


@registry.agent("close_plan.order")
def order(ctx, items):
    return sorted(items, key=lambda t: t["kind"] == "epic")  # эпики после задач: шаги детей уже посчитаны


close_plan = registry.pipeline(
    "close_plan",
    [Produce(lambda ctx: None), select, order, ForEach(one, on_error="collect"), report],
)


def lines(led, key: str) -> list[str]:
    """Для orc_status: «до закрытия» по close.<KEY>."""
    from orchestrator.agents.care.tickets import open_items

    d = units.get(led, key, "close")
    if not d:
        return []
    head = (
        "до закрытия" + (f" (эпик: закрыто {d['progress'][0]}/{d['progress'][1]})" if d.get("progress") else "") + ":"
    )
    # «ждём / напомнить» — из открытых пунктов сейчас, а не из снимка плана (раз в день): снятый пункт не висит до
    # утра (04.12: «ждём мерж adas-spec!163» после мержа, чат отвечал по снимку)
    steps, live = [], open_items.steps(led, key)
    for s in d.get("steps") or []:
        if s.get("prereq"):
            steps, live = steps + live, []
        else:
            steps.append(s)
    steps += live
    return [head] + [f"  [{s['who']}] {s['what']}" for s in steps] if steps else [head + " шагов нет"]


def _short_step(text: str) -> str:
    """Шаг без повторов-префиксов: «Need Info — ответить…» → «ответить…», «нет вывода анализа: X» → «нет вывода: X»."""
    t = re.sub(r"^Need Info — ", "", text.strip())
    return re.sub(r"^нет вывода анализа: ", "нет вывода: ", t)


def _json(raw: str):
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return {}


def _clip(text: str, n: int = 160) -> str:
    """Обрезка по границе слова с многоточием."""
    t = " ".join(str(text).split())
    if len(t) <= n:
        return t
    cut = t[:n].rsplit(" ", 1)[0].rstrip(",;:—-")
    return cut + "…"


def digest_lines(led, shown: set | None = None) -> list[str]:
    """Раздел дайджеста «чтобы закрыть»: эпики — прогресс и сколько шагов от меня; задачи — первый мой шаг.
    Задачи, уже показанные в «ждут тебя» (shown), не повторяем. Из state, без запросов."""
    shown = shown or set()
    rows = [d for d in units.scan(led, "close").values() if isinstance(d, dict) and d]
    epics = sorted((d for d in rows if d.get("kind") == "epic"), key=lambda d: d.get("key", ""))
    tasks = sorted((d for d in rows if d.get("kind") != "epic"), key=lambda d: d.get("key", ""))
    out, in_epic = [], set()
    for d in epics:
        p = d.get("progress") or [0, 0]
        mine = [s for s in d.get("steps") or [] if s.get("who") == ME]
        close = next((s["what"] for s in mine if "закрыть эпик" in s["what"]), "")
        where = []  # где мой ход: ключ дочерней задачи (её шаг — строкой ниже или в «ждут тебя») или шаг MR эпика
        for st in mine:
            text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", st["what"])  # markdown-ссылки — в текст
            m = re.match(r"([A-Z][A-Z0-9]+-\d+)(?: \[[^\]]*\])?(?: у [^:]+)?: (.*)", text)
            where.append(f"{m.group(1)} — {_clip(_short_step(m.group(2)), 90)}" if m else _clip(text, 90))
            if m:
                in_epic.add(m.group(1))
        tail = f"; {close}" if close else (f"; твой ход: {', '.join(dict.fromkeys(where))}" if where else "")
        out.append(
            f"- эпик [{d['key']}](https://jira.e-kama.com/browse/{d['key']}) {_clip(d.get('title', ''), 50)} — "
            f"закрыто {p[0]}/{p[1]}{tail}"
        )
    for d in tasks:
        mine = [s for s in d.get("steps") or [] if s.get("who") == ME]
        if not mine or d["key"] in shown or d["key"] in in_epic:  # шаг уже в «ждут тебя» или в строке эпика
            continue
        out.append(
            f"- [{d['key']}](https://jira.e-kama.com/browse/{d['key']}) {_clip(d.get('title', ''), 50)}: "
            f"{_clip(mine[0]['what'])}"
        )
    return out
