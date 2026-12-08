"""task_review — ревью задачи целиком, одна джоба на два режима. С 21.11 режим «код» — только итоговая проверка перед
закрытием (все MR задачи влиты, открытых нет): во время работы соответствие задаче проверяет ревью MR (agents/care/
review.py — тикет, план и другие MR задачи в его промпте; недоделанное — тред в MR с цитатой из задачи).

Режимы (тип задачи — один раз, общий отбор и пропуски):
- «код»: закрывает ли суммарная правка её MR то, что требует тикет (ниже);
- «анализ»: есть ли в моих комментариях вывод по каждому пункту «Результата», нет ли противоречий —
  agents/care/tickets/analysis_review.py. Ждёт уточнений владельца (план без шагов, с needs) — не проверяем.

Ревью MR смотрит один дифф и не знает, всё ли сделано по тикету (кросс-репо: доки в другой репе, тест,
бамп в потребителе). Здесь — тикет ↔ все MR задачи разом (ADAS-54796: в MR был только пример, доки
туториала и user guide не дошли; ревьюер на эталоне это нашёл, на сделанных задачах — молчал).

- очередь: мои тикеты, по которым есть MR (открытые/смерженные); дедуп — по набору MR и их head-sha:
  новый коммит или новый MR → новое ревью;
- ход: свежая сессия orc-reader (не сессия задачи — не глазами автора): описание тикета (без комментариев),
  план задачи, если есть, файл с диффом всех MR → {done, summary, gaps[{quote, missing, mr}]};
- задача на анализ (code_task false: результат — вывод/вердикт, MR вспомогательные) — по MR не закрывается,
  jira_close её не трогает (ADAS-54609: MR логирования DaDebug смержен, а анализ — нет);
- фильтр в коде: пробел без дословной цитаты из тикета выбрасывается (защита от придумок модели);
- пробел с открытым моим MR → задание в очередь work: ход сессии задачи дописывает в тот же MR, итог —
  в канал; без MR (новая репа, всё уже смержено) → «❗ к тебе». В тикет промежуточное не пишем —
  только итог при закрытии (agents/care/tickets/close.py берёт summary ревью и ждёт чистого ревью).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time

from orchestrator.services import units
from orchestrator.services.disclosure import plain, role_of
from orchestrator.core.errors import SkipItem
from orchestrator.agents import prompts, work
from orchestrator.agents.inbox import queue
from orchestrator.agents.taskctx import READER, open_task_session, save_session, tracedir
from orchestrator.agents.care.tickets.ticket_mrs import all_mrs, my_tickets

WORK_KIND = "task_review.work"
_LIVE = ("opened", "locked", "merged")


def _norm(s: str) -> str:
    """Для сверки цитаты с тикетом: только буквы/цифры, нижний регистр (разметка Jira, пробелы — мимо)."""
    return re.sub(r"[\W_]+", "", (s or "").lower())


def signature(mrs: list[dict]) -> str:
    """Набор MR задачи (живые: открытые и смерженные) с их head-sha → ключ ревью."""
    refs = sorted(f"{m['id']}@{(m.get('sha') or '')[:12]}" for m in mrs if m.get("state") in _LIVE)
    return hashlib.sha1(" ".join(refs).encode()).hexdigest()[:16] if refs else ""


def state(ctx, key: str) -> dict:
    """Последнее ревью задачи: {sig, done, summary, gaps} ({} — не было)."""
    return units.get(ctx.ledger, key, "review")


def enabled(ctx) -> bool:
    return bool(ctx.settings.get("task_review.enabled", True))


def select(ctx, _p):
    """Мои незакрытые тикеты с MR, у которых набор MR / head-sha поменялся с прошлого ревью."""
    if not enabled(ctx):
        return []
    from orchestrator.agents.care.events import wake

    g = wake.gate(ctx, "task-review")  # полный обход раз в 2 ч, между ними — тикеты с событиями по их MR
    if g is None:
        return []
    full, pending = g
    try:
        tickets = my_tickets(ctx) or []
        if not full:
            tickets = [t for t in tickets if (t.get("id") or t.get("key")) in pending]
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"task_review: Jira недоступна ({type(e).__name__}) — пропуск")
        return []
    from orchestrator.agents.care.tickets import analysis_review as AR

    out = []
    for t in tickets:
        key = t.get("id") or t.get("key")
        # одно правило пропуска на оба режима: закрыт джобой или ждёт уточнений владельца (ADAS-52487)
        if not key or ctx.ledger.done("jira_close", key) or AR.awaiting_owner(ctx, key):
            continue
        if AR.is_analysis(ctx, key, t):  # режим «анализ»: выводы в комментариях против «Результата»
            item = AR.candidate(ctx, t)
            if item:
                out.append(item)
            continue
        mrs = [m for m in all_mrs(ctx, key) if m.get("state") in _LIVE]
        if not ctx.settings.get("task_review.during_work", False) and any(m.get("state") == "opened" for m in mrs):
            # пока есть открытый MR, задачу сверяет ревью MR (тикет — в его промпте, недоделанное — тредом в MR,
            # правит gitlab-comments; 21.11). Здесь — только итог: все MR влиты → полнота по всем репам перед закрытием
            continue
        sig = signature(mrs)
        prev = state(ctx, key)
        # 26.11 (ревью): «по коду всё, но не закрываю — открыт пункт» сохраняло sig, и после закрытия пункта задача
        # больше не перепроверялась (sig — только MR/head): тикет висел. Блокеры ушли — ревью заново
        unblocked = bool(prev.get("blocked")) and not _open_left(ctx, key)
        if sig and (prev.get("sig") != sig or unblocked):
            item = {"key": key, "title": t.get("title", ""), "mrs": mrs, "sig": sig}
            if _only_autopush(ctx, key, prev, mrs):
                item["mode"] = "followup"
            elif _reviewed_recently(ctx, key):
                continue  # head сдвинулся опять — полное ревью не чаще min_interval_min (ADAS-55267: 7 раз за вечер)
            out.append(item)
    ctx.log.info(f"task_review: к ревью {len(out)}")
    return out


def _reviewed_recently(ctx, key: str) -> bool:
    """Полное ревью задачи было меньше task_review.min_interval_min назад. Head MR задачи двигают бамп, ребейз,
    правки ревью — каждый сдвиг не повод заново гонять модель по всей задаче: изменения дождутся интервала."""
    try:
        last = float(ctx.ledger.get_state(f"task_review.at.{key}", "0") or 0)
    except ValueError:
        return False
    return time.time() - last < 60 * float(ctx.settings.get("task_review.min_interval_min", 180))


def _only_autopush(ctx, key: str, prev: dict, mrs: list[dict]) -> bool:
    """С прошлого ревью изменился только мой автопуш по его пробелам (тот же набор MR, сдвинутые head — ровно
    те, что запушила очередь task_review.work) → прицельная проверка прошлых пробелов, а не полное ревью."""
    heads, gaps = prev.get("heads") or {}, prev.get("gaps") or []
    if not heads or not gaps or prev.get("done") or set(heads) != {m["id"] for m in mrs}:
        return False
    try:
        pushed = ctx.ledger.get_json(f"task_review.autopush.{key}", {})
    except ValueError:
        return False
    moved = [m for m in mrs if (m.get("sha") or "") != heads.get(m["id"], "")]
    return bool(moved) and all(pushed.get(m["id"]) and (m.get("sha") or "").startswith(pushed[m["id"]]) for m in moved)


def _delta_file(ctx, key: str, prev: dict, mrs: list[dict]) -> str:
    """Дифф «прошлый head → новый» по сдвинутым MR (только автоправка) — файл в traces."""
    gl, parts = ctx.services.gitlab, []
    for m in mrs:
        old, new = (prev.get("heads") or {}).get(m["id"], ""), m.get("sha") or ""
        if not old or old == new:
            continue
        proj = m["id"].split("!")[0]
        try:
            cmp = gl.cli.json("GET", f"/api/v4/projects/{gl._enc(proj)}/repository/compare?from={old}&to={new}") or {}
            body = "\n".join(f"--- {d['old_path']}\n+++ {d['new_path']}\n{d['diff']}" for d in cmp.get("diffs") or [])
        except Exception as e:  # noqa: BLE001
            body = f"(дифф не получен: {type(e).__name__})"
        parts.append(f"### {m['id']}: {old[:9]} → {new[:9]}\n\n{body}")
    path = os.path.join(tracedir(ctx), f"taskreview-fu-{key}-{ctx.run_id}.diff")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n\n".join(parts)[:150000])
    return path


def followup(ctx, item: dict) -> dict:
    """Прицельная проверка после автоправки (как follow-up ревью MR): по каждому прошлому пробелу — закрыт ли."""
    key, mrs = item["key"], item["mrs"]
    prev = state(ctx, key)
    gaps = prev.get("gaps") or []
    prompt = prompts.render(
        "task_review.followup",
        ticket=key,
        diff=_delta_file(ctx, key, prev, mrs),
        gaps="\n".join(f"#{n} «{g['quote']}» — не хватало: {g['missing']}" for n, g in enumerate(gaps, 1)),
    )
    data, _ = work.turn(ctx, ctx.services.engine, prompt, "", READER, "taskreview-fu")
    if not isinstance(data, dict) or "items" not in data:
        raise SkipItem(f"{key}: ответ проверки не разобран — повторю")
    closed = {int(i.get("n", 0)) for i in data.get("items") or [] if isinstance(i, dict) and i.get("closed") is True}
    left = [g for n, g in enumerate(gaps, 1) if n not in closed]
    rec = {
        **prev,
        "sig": item["sig"],
        "done": not left,
        "gaps": left,
        "heads": {m["id"]: m.get("sha") or "" for m in mrs},
    }
    if not ctx.dry_run:
        units.put(ctx.ledger, key, "review", rec)
    ctx.ledger.audit(
        "task_review.followup",
        key,
        "done" if not left else "gaps",
        f"закрыто {len(gaps) - len(left)} из {len(gaps)}",
        run_id=ctx.run_id,
    )
    if left:
        text = "; ".join(f"«{g['quote'][:80]}» — {g['missing'][:120]}" for g in left)
        ctx.report(
            key,
            f"❗ к тебе: после автоправки не закрыто — {text}; больше не правлю",
            once=f"task_review:{key}:{item['sig']}:fu",
        )
    else:
        ctx.report(
            key,
            f"ревью задачи: автоправка закрыла все пробелы ({len(gaps)})",
            once=f"task_review:{key}:{item['sig']}:fu",
        )
    ctx.log.info(f"task_review {key}: прицельная проверка — закрыто {len(gaps) - len(left)} из {len(gaps)}")
    return {"ticket": key, "done": not left, "queued": 0, "human": len(left), "followup": True}


def _plan(ctx, key: str) -> str:
    plan = units.get(ctx.ledger, key, "plan")
    steps = "\n".join(
        f"- {s.get('repo') or '—'}: {s.get('title') or s.get('do') or s.get('action') or ''}"
        for s in plan.get("steps") or []
    )
    return f"{plan.get('deliverable', '')}\n{steps}".strip()


def _diff_file(ctx, key: str, mrs: list[dict]) -> str:
    """Дифф всех MR задачи одним файлом в traces (модель читает его read — в промпт не влезает)."""
    gl, parts, index = ctx.services.gitlab, [], []
    cap = int(ctx.settings.get("task_review.max_diff_chars", 150000))
    lock = re.compile(r"\.lock$|package-lock\.json$")
    for m in mrs:
        try:
            # оглавление (файл +/−) и без lock-файлов — читать диапазонами (аудит 21.11)
            ch = gl.changes(m["id"])
            for c in ch:
                ls = (c.get("diff") or "").splitlines()
                index.append(
                    f"{m['id'].rsplit('/', 1)[-1]}  {c['new_path']}  "
                    f"+{sum(x.startswith('+') for x in ls)} -{sum(x.startswith('-') for x in ls)}"
                    + ("  (lock — не показан)" if lock.search(c["new_path"]) else "")
                )
            d = "\n".join(
                f"--- {c['old_path']}\n+++ {c['new_path']}\n{c.get('diff', '')}"
                for c in ch
                if not lock.search(c["new_path"])
            )
        except Exception as e:  # noqa: BLE001
            d = f"(дифф не получен: {type(e).__name__})"
        parts.append(
            f"### {m['id']} — {m.get('title', '')}\nсостояние: {m.get('state')}, "
            f"ветка {m.get('branch', '')}, head {(m.get('sha') or '')[:9]}\n\n{d}"
        )
    text = "\n\n".join(parts)
    if index:
        text = "## ОГЛАВЛЕНИЕ (MR  файл  +/− строк)\n" + "\n".join(index) + "\n\n" + text
    if len(text) > cap:
        text = text[:cap] + "\n\n(дифф обрезан — остальное смотри git на чтение в workspace)"
    path = os.path.join(tracedir(ctx), f"taskreview-{key}-{ctx.run_id}.diff")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def _agreed(ctx, mrs: list[dict]) -> str:
    """Договорённости ревью MR: описание MR и реплики людей в обсуждениях (не ИИ, не системные). Объём меняют
    там (ADAS-53560: reqs!18 после 51 замечания ушёл в SCD/data-flows/DA.md без чисел — ревьюер задачи
    сверял с исходным тикетом и находил «пробелы», о которых уже договорились)."""
    from orchestrator.services.disclosure import is_ai

    gl, parts = ctx.services.gitlab, []
    cap = int(ctx.settings.get("task_review.agreed_chars", 8000))
    for m in mrs:
        try:
            full = gl.get_mr(m["id"]) or {}
            proj, iid = m["id"].split("!")
            notes = []
            for d in gl._discussions(proj, int(iid)):
                for n in d.get("notes") or []:
                    body = (n.get("body") or "").strip()
                    if n.get("system") or not body or is_ai(body):
                        continue
                    notes.append(f"  {(n.get('author') or {}).get('username', '?')}: {' '.join(body.split())[:400]}")
        except Exception:  # noqa: BLE001 — без договорённостей ревью всё равно возможно
            continue
        desc = " ".join((full.get("description") or "").split())[:1500]
        parts.append(
            f"### {m['id']}\nописание: {desc or '(пусто)'}"
            + ("\nобсуждения:\n" + "\n".join(notes[-25:]) if notes else "")
        )
    text = "\n\n".join(parts)
    if not text:
        return ""
    return "Договорённости ревью MR (описания и реплики людей):\n" + (text[:cap] + ("…" if len(text) > cap else ""))


def claims(ctx, key: str) -> str:
    """Последний ответ задачи в тикет (подпись ассистента задачи) — что мы заявили сделанным. ADAS-52713:
    ответ утверждал DA-часть, которой нет ни в одном MR; ревью сверяло только тикет с диффом."""
    jira = ctx.services.jira
    try:
        comments = jira.comments_full(key)
    except Exception:  # noqa: BLE001 — без ответа ревью идёт как раньше
        return ""
    mine = [str(c.get("body") or "") for c in comments or [] if role_of(str(c.get("body") or "")) == "task"]
    return plain(mine[-1])[:6000] if mine else ""


def unlanded(ctx, key: str, mrs: list[dict]) -> list[dict]:
    """Репы из плана задачи, в которых у неё нет ни одного MR: правка там не запушена (красная сборка,
    пропуск) — пробел по факту, без модели. ADAS-52713: navigation собрался красным и не запушен, а ревьюер
    по диффам LMB и adas-spec ответил «всё по тикету»."""
    plan = units.get(ctx.ledger, key, "plan")
    have = {str(m.get("id", "")).split("!")[0] for m in mrs}
    want: dict[str, int] = {}
    for st in plan.get("steps") or []:
        repo = str(st.get("repo") or "").strip()
        if repo:
            want[repo] = want.get(repo, 0) + 1
    return [
        {
            "quote": "план задачи",
            "missing": f"по плану {n} шаг(а) в {repo}, а MR в этой репе нет — правка "
            "не запушена (сборка красная или шаг пропущен)",
            "mr": "",
        }
        for repo, n in want.items()
        if repo not in have
    ]


def verify(gaps: list, ticket_text: str, open_ids: set) -> list[dict]:
    """Пробелы с дословной цитатой из тикета (≥ 12 значащих символов); mr — только из открытых моих."""
    body, out = _norm(ticket_text), []
    for g in gaps or []:
        if not isinstance(g, dict):
            continue
        q = _norm(g.get("quote", ""))
        if len(q) < 12 or q not in body or not str(g.get("missing") or "").strip():
            continue
        mr = str(g.get("mr") or "").strip()
        out.append(
            {"quote": str(g["quote"]).strip(), "missing": str(g["missing"]).strip(), "mr": mr if mr in open_ids else ""}
        )
    return out


def _open_left(ctx, key: str) -> bool:
    from orchestrator.agents.care.tickets.open_items import open_list

    return bool(open_list(ctx.ledger, key))


def _blockers(ctx, key: str, mine: list[dict]) -> list[str]:
    """Что мешает считать задачу сделанной, кроме пробелов по тикету: красный CI открытого MR, открытые пункты
    задачи. 22.11 (ревью сессий ADAS-55324): «done, 0 пробелов» при красном CI и невозвращённом указателе
    подмодуля — тикет шёл к закрытию с несделанным."""
    from orchestrator.agents.care.tickets.open_items import open_list

    out = [
        f"CI {m['id'].rsplit('/', 1)[-1]}: {(m.get('pipeline') or {}).get('status')}"
        for m in mine
        if (m.get("pipeline") or {}).get("status") in ("failed", "canceled")
    ]
    left = open_list(ctx.ledger, key)
    if left:
        out.append(f"открытых пунктов {len(left)}: " + "; ".join(str(p.get("what", ""))[:60] for p in left[:3]))
    return out


def _mine_open(ctx, mrs: list[dict]) -> list[dict]:
    gl, out = ctx.services.gitlab, []
    for m in mrs:
        if m.get("state") not in ("opened", "locked"):
            continue
        full = gl.get_mr(m["id"])
        if full and full.get("mine"):
            out.append({**m, **full})
    return out


def review_one(ctx, item: dict):
    """Тикет ↔ все MR задачи разом → пробелы. Правила — в порядке проверки:

    * свежая сессия reader (не сессия задачи — не глазами автора); ответ не разобран — SkipItem, повтор;
    * задача на анализ (code_task false) — по MR не закрывается, пробелы не ищем;
    * пробел без дословной цитаты из тикета или нашего ответа — выброшен (защита от придумок модели);
    * по коду всё, но красный CI открытого MR или открытые пункты задачи — не «сделано»;
    * пробел с открытым моим MR — задание в work (не больше task_review.max_autofix автоправок на тикет, дальше —
      мне); без MR — «❗ к тебе». В тикет промежуточное не пишем.
    """
    if item.get("mode") == "followup":
        return followup(ctx, item)
    if item.get("mode") == "analysis":
        from orchestrator.agents.care.tickets.analysis_review import review_one as analysis_one

        return analysis_one(ctx, item)
    key, mrs = item["key"], item["mrs"]
    tk = ctx.services.jira.issue(key)
    ticket_text = f"{tk.get('summary') or item.get('title', '')}\n\n{tk.get('description') or ''}".strip()
    mine = _mine_open(ctx, mrs)
    said = claims(ctx, key)
    data = _review_turn(ctx, key, mrs, mine, ticket_text, said)
    # задача на анализ (результат — вывод, а не правка): MR в ней вспомогательные и задачу не закрывают
    code_task = data.get("code_task") is not False
    raw = (data.get("gaps") or []) if code_task else []
    gaps = verify(raw, f"{ticket_text}\n\n{said}", {m["id"] for m in mine})  # цитата — из тикета или из нашего ответа
    dropped = len(raw) - len(gaps)
    if code_task:
        gaps += unlanded(ctx, key, mrs)
    blockers = _blockers(ctx, key, mine) if code_task and not gaps else []
    done = code_task and not gaps and not blockers
    _remember(ctx, key, item, data, code_task, done, gaps, blockers)
    ctx.ledger.audit(
        "task_review", key, "done" if done else "gaps", f"{len(gaps)} пробелов, отброшено {dropped}", run_id=ctx.run_id
    )
    if not code_task:
        ctx.log.info(f"task_review {key}: задача на анализ — MR вспомогательные, закрытие по MR не предлагаю")
        return {"ticket": key, "status": "analysis", "done": False, "analysis": True, "queued": 0, "human": 0}
    ctx.log.info(
        f"task_review {key}: {'всё по тикету' if done else f'пробелов {len(gaps)}'}"
        + (f" (без цитаты из тикета отброшено {dropped})" if dropped else "")
    )
    if done:
        return {"ticket": key, "status": "done", "done": True, "queued": 0, "human": 0}
    if blockers:
        ctx.log.info(f"task_review {key}: по коду всё, но не закрываю — {'; '.join(blockers)}")
        return {"ticket": key, "status": "blocked", "done": False, "blocked": blockers, "queued": 0, "human": 0}
    queued, human = _hand_out(ctx, key, item["sig"], gaps, mine)
    return {"ticket": key, "status": "gaps", "done": False, "queued": queued, "human": human}


def _review_turn(ctx, key: str, mrs: list[dict], mine: list[dict], ticket_text: str, said: str) -> dict:
    """Ход ревьюера (свежая сессия reader): тикет, план, дифф всех MR, договорённости, наш ответ → {done, gaps, …}."""
    prompt = prompts.render(
        "task_review.review",
        ticket=key,
        ticket_text=ticket_text[:20000],
        plan=prompts.block(prompts.render("task_review.plan", plan=_plan(ctx, key))) if _plan(ctx, key) else "",
        diff=_diff_file(ctx, key, mrs),
        mrs="\n".join(f"- {m['id']} ({m.get('state')}) «{m.get('title', '')}»" for m in mrs),
        agreed=_agreed(ctx, mrs),
        claims=prompts.render("task_review.claims", claims=said) if said else "",
        open_mrs="\n".join(f"- {m['id']}" for m in mine) or "(нет — всё смержено)",
    )
    data, _ = work.turn(ctx, ctx.services.engine, prompt, "", READER, "taskreview")
    if not isinstance(data, dict) or "done" not in data:
        raise SkipItem(f"{key}: ответ ревьюера не разобран — повторю")
    return data


def _remember(ctx, key: str, item: dict, data: dict, code_task: bool, done: bool, gaps: list, blockers: list) -> None:
    """Итог ревью — в ledger (по нему закрытие задачи ждёт чистого ревью) и время ревью."""
    mrs = item["mrs"]
    rec = {
        "sig": item["sig"],
        "done": done,
        "code_task": code_task,
        "summary": str(data.get("summary") or "").strip()[:1500],
        "gaps": gaps,
        "mrs": [m["id"] for m in mrs],
        "heads": {m["id"]: m.get("sha") or "" for m in mrs},
        "blocked": blockers,
    }
    if not ctx.dry_run:
        units.put(ctx.ledger, key, "review", rec)
        ctx.ledger.set_state(f"task_review.at.{key}", str(time.time()))


def _hand_out(ctx, key: str, sig: str, gaps: list[dict], mine: list[dict]) -> tuple[int, int]:
    """Пробелы по MR: открытый мой MR — задание в work (до task_review.max_autofix на тикет), без MR или сверх
    потолка — мне. → (в работу, мне)."""
    by_mr: dict = {}
    for g in gaps:
        by_mr.setdefault(g["mr"], []).append(g)
    queued = human = 0
    for mr_id, gs in by_mr.items():
        text = "; ".join(f"«{g['quote'][:80]}» — {g['missing'][:160]}" for g in gs)
        rounds = int(ctx.ledger.get_state(f"task_review.autofix.{key}", "0") or 0)
        if mr_id and rounds >= int(ctx.settings.get("task_review.max_autofix", 1)):
            # потолок автоправок на тикет (ревью кода, M4): после своей правки повторное ревью — проверка, а не
            # новый круг «ревью → правка → пуш → ревью»
            ctx.report(
                key,
                f"❗ к тебе: после автоправки ({rounds}) ревью задачи снова видит пробел — {text}; "
                f"больше не правлю, посмотри {mr_id.rsplit('/', 1)[-1]}",
                # раз на тикет и MR: потолок автоправок достигнут — дальше человек; по цитате было 7 одинаковых ❗
                # (модель каждый раз пересказывает пробел по-своему)
                once=f"task_review:{key}:{mr_id}:cap",
            )
            human += len(gs)
        elif mr_id:
            mr = next(m for m in mine if m["id"] == mr_id)
            payload = {
                "ticket": key,
                "mr": {k: mr.get(k) for k in ("id", "project", "branch", "target", "title", "web_url", "mine", "sha")},
                "tasks": [
                    [n, {"task": f"По тикету требуется: «{g['quote']}». В MR задачи этого нет: " f"{g['missing']}"}]
                    for n, g in enumerate(gs, 1)
                ],
            }
            if queue.enqueue(ctx, WORK_KIND, f"{key}@{sig}#{mr_id}", payload) and not ctx.dry_run:
                ctx.ledger.set_state(f"task_review.autofix.{key}", str(rounds + 1))
            ctx.report(
                key,
                f"ревью задачи: не хватает — {text}; доделываю в {mr_id.rsplit('/', 1)[-1]}",
                once=f"task_review:{key}:{sig}:{mr_id}",
            )
            queued += len(gs)
        else:
            ctx.report(
                key,
                f"❗ к тебе: ревью задачи — не хватает (открытого MR под правку нет): {text}",
                once=f"task_review:{key}:{sig}:human",
            )
            human += len(gs)
    return queued, human


@queue.handler(WORK_KIND)
def run_queued(ctx, p) -> dict:
    """Пробелы ревью задачи: ход сессии задачи дописывает в её MR → итог в канал (в тикет не пишем).
    Под локом сессии задачи (порядок «сессия → репа»)."""
    from orchestrator.core.slots import session_chain
    from orchestrator.agents.taskctx import lockdir, session_key

    with session_chain(session_key(ticket=p["ticket"]), lockdir(ctx)):
        return fill_gaps(ctx, p)


def fill_gaps(ctx, p) -> dict:
    """Задание пробелов ревью задачи. Правила — в порядке проверки:

    * MR ушёл вперёд с момента постановки — задание устарело (пересчитает следующее ревью задачи);
    * в ветке недавние чужие коммиты — не вмешиваемся, мне;
    * правка — work.execute в сессии задачи (общая посадка); ход не разобран — RuntimeError, очередь повторит;
    * не доделано (пропущено, правка не легла) — мне.
    """
    key, mr = p["ticket"], p["mr"]
    works = [(int(n), v) for n, v in p["tasks"]]
    now = ctx.services.gitlab.get_mr(mr["id"])
    if now and mr.get("sha") and now.get("sha") and now["sha"] != mr["sha"]:
        # 22.11 (ревью сессий ADAS-55324): пробелы считались на head в момент постановки в очередь, к запуску
        # MR ушёл вперёд — модель весь ход сверяла устаревшее задание с кодом. Пересчитает следующее ревью задачи.
        ctx.log.info(f"{key}: {mr['id']} ушёл с {mr['sha'][:8]} на {now['sha'][:8]} — задание ревью задачи устарело")
        return {"ticket": key, "status": "stale", "done": 0, "left": 0, "stale": True}
    busy = work.foreign_recent(ctx, mr)
    if busy:  # в ветке сейчас работает не демон — не вмешиваемся
        ctx.report(
            key,
            f"❗ к тебе: ревью задачи, {mr['id'].rsplit('/', 1)[-1]} — в ветке недавние чужие коммиты "
            f"({', '.join(busy[:3])}); автоправку не делаю: " + "; ".join(v["task"][:100] for _, v in works),
            once=f"task_review.work:{key}:{mr['id']}:busy:{busy[0]}",
        )
        return {"ticket": key, "status": "busy", "done": 0, "left": len(works), "busy": True}
    done, skipped, sha, pushed = _fix_turn(ctx, key, mr, works)
    left = _report_fix(ctx, key, mr, works, done, skipped, sha, pushed)
    return {"ticket": key, "status": "left" if left else "done", "done": len(done), "left": len(left)}


def _fix_turn(ctx, key: str, mr: dict, works: list) -> tuple[dict, dict, str, bool | None]:
    """Ход сессии задачи по пробелам + посадка (work.execute) → (сделанное, пропущенное, sha, pushed)."""
    from orchestrator.agents.inbox import act, core

    eng = ctx.services.engine  # движок сессии задачи — тот же, что у её work из Jira
    skey, _ = core.session_for(key, None, "")
    sid, prefix = open_task_session(ctx, skey, key, None, "taskreview-ctx", eng=eng)
    tasks = "\n".join(f"#{n} {v.get('task') or v.get('why') or ''}" for n, v in works)
    sent: list[str] = []
    done, skipped, sha, pushed, sid, bad = work.execute(
        ctx,
        eng,
        sid,
        mr,
        lambda repo, sid0=sid: act.work_prompt(prefix, key, mr, tasks, repo, ctx, sid0, sent),
        "taskreview",
        lambda d: "fix: " + "; ".join(x["summary"] for x in d.values())[:200] + f" ({key})",
        ns=[n for n, _ in works],
    )
    if sid and not ctx.dry_run:
        save_session(ctx, skey, sid, "taskreview", eng)
        prompts.mark_sent(ctx, sid, sent)
    if bad:
        raise RuntimeError(f"{key}: ход доработки по ревью задачи не разобран — повторю")
    return done, skipped, sha, pushed


def _report_fix(ctx, key: str, mr: dict, works: list, done: dict, skipped: dict, sha: str, pushed) -> dict:
    """Итог доработки — в канал: дописал / уже есть; не доделанное — мне. → {n: почему не доделано}."""
    short = mr["id"].rsplit("/", 1)[-1]
    link = f"[{short}]({mr.get('web_url', '')})" if mr.get("web_url") else short
    if done and pushed:
        if sha and not ctx.dry_run:  # свой пуш: следующее ревью этого head — прицельная проверка, не полное
            got = ctx.ledger.get_json(f"task_review.autopush.{key}", {})
            ctx.ledger.set_state(f"task_review.autopush.{key}", json.dumps({**got, mr["id"]: sha}))
        what = "; ".join(d["summary"] for d in done.values())[:300]
        ctx.report(key, f"ревью задачи: дописал в {link} (коммит `{sha}`) — {what}")
    elif done and pushed is None:  # дерево не менялось: нужное уже есть — сделано, не «правка не легла» (как act.py)
        what = "; ".join(d["summary"] for d in done.values())[:300]
        ctx.report(key, f"ревью задачи: в {link} уже есть, в коде ничего не менял — {what}")
    left = {
        n: skipped.get(n) or "правка не легла (сборка/проверки)" for n, _ in works if n not in done or pushed is False
    }
    if left:
        ctx.report(
            key,
            f"❗ к тебе: ревью задачи, {link} — не доделано: "
            + "; ".join(f"{dict(works)[n]['task'][:100]} ({why})" for n, why in left.items()),
            once=f"task_review.work:{key}:{mr['id']}:{mr.get('sha', '')}",
        )
    return left


def report(ctx, results):
    results = [r for r in results if r]
    ok = sum(1 for r in results if r.get("done"))
    ctx.log.info(
        f"task_review готово: тикетов={len(results)} чисто={ok} "
        f"в работу={sum(r.get('queued', 0) for r in results)} тебе={sum(r.get('human', 0) for r in results)}"
    )
    return {"tickets": len(results), "clean": ok, "details": results}
