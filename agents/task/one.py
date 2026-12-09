"""Одна задача: тикет → план (или продолжение прошлого) → правка по репам / решение анализа → итог в тикет и строка
мне. Правила — в порядке проверки:

* вся цепочка ходов — под локом сессии задачи: другая джоба не вклинится в ту же сессию;
* тикет не прочитан (Jira лежит) — ConnectionError: очередь вернёт задачу без счёта попытки, вслепую не планируем;
* land_only (джоба land) — только прошлый план с патчем; задача изменилась или патча нет — полное продолжение в work;
* задача не изменилась (подпись: заголовок, описание, комментарии людей) — продолжение прошлого плана без нового
  хода; шаги, всё ещё ждущие своего (сборки, мержа), — в итог с причиной и путём к патчу;
* правка — ОДИН ход dev на все шаги; чекауты и локи всех реп — до хода, в общем порядке (по имени репы);
* только мой открытый MR задачи; MR на ручной паузе — не правим; чужой MR с тем же ключом — своя ветка;
* по репе: пины пакетов задачи → lock → стиль → сборка → гейт AW → один ход починки; без зелёной нет push,
  красная — патч в traces, чекаут откатан; пакеты задачи садятся первыми;
* ответ в тикет — по фактам приземления (recap), на месте своего прошлого итога;
* dry: правка — патчем, комментарий и MR — в traces, сессия в ledger не пишется.
"""

from __future__ import annotations
import time
from orchestrator.agents.shared import prompts
from orchestrator.agents.shared.session import lockdir, session_key, task_session
from orchestrator.core.services.bags.passports import passports as _bag_passports
from orchestrator.core.services.bags.passports import prefetch as _prefetch_bags
from orchestrator.agents.task.change import implement
from orchestrator.agents.task.finish import not_done, post_comment, recap, report_task, save_task_session
from orchestrator.agents.task.plan import remember_plan, continuation, landable, plan_turn, solve_turn, still_blocked
from orchestrator.agents.task.render import jira_comment, plan_text
from orchestrator.agents.task.ticket import read_task, start_ticket


def task_one(ctx, ticket):
    """Тикет → анализ и план → правка по шагам → MR → ответ в тикет (под acting-гейтом). Цепочка ходов —
    под локом сессии задачи (архитектура c)."""
    from orchestrator.core.slots import session_chain

    key = (ticket.get("key") or ticket.get("id")) if isinstance(ticket, dict) else str(ticket)
    with session_chain(session_key(ticket=key), lockdir(ctx)):
        return run_one_task(ctx, ticket)


def run_one_task(ctx, ticket) -> dict:
    """ticket — ключ или задание {key, request, thread, change, source, land_only}."""
    key, tk, opts, sig = read_task(ctx, ticket)
    skey, eng = session_key(ticket=key), ctx.services.engine
    if opts["land_only"]:
        # посадка отложенного шага (джоба land): только по прошлому плану с патчем; задача с тех пор изменилась или
        # патча нет — полное продолжение в work (новый план), здесь ничего не делаем
        plan = continuation(ctx, key, sig, opts["change"]) if landable(ctx.ledger, key) else None
        if not plan:
            return _resume_instead_of_land(ctx, key, opts["request"])
    else:
        tk = {**tk, "bag_passports": _bag_passports(ctx, _prefetch_bags(ctx, tk))}
        plan = continuation(ctx, key, sig, opts["change"])
    start_ticket(ctx, key, tk)

    blocked: list[dict] = []
    if plan:
        sid = task_session(ctx, skey, eng)
        blocked = _continue_plan(ctx, key, plan, tk, opts)
    else:
        plan, sid = plan_turn(ctx, tk, task_session(ctx, skey, eng), eng)
    plan["summary"] = tk.get("summary", "")
    code = _fill_repos(plan)
    ctx.log.info(f"task {key}: {plan['type']}, шагов {len(plan['steps'])}\n" + plan_text(plan["steps"]))

    results, sid = _work(ctx, key, plan, code, sid, eng)
    results += blocked
    # шаги одной репы садятся одной правкой и несут один статус — строка на репу, не на шаг (01.12: «не пушу» ×5)
    for line in dict.fromkeys(f"task {key} / {r['repo']}: {r.get('status', '?')}" for r in results):
        ctx.log.info(line)

    save_task_session(ctx, skey, sid, eng)
    if not ctx.dry_run and (sid or plan.get("continued")):
        remember_plan(ctx, key, plan, results, sig)
    plan["jira_comment"] = recap(ctx, key, plan, results, sid, eng)
    edits = [r for r in results if r.get("repo")]
    landed = not edits or any(r.get("mr") for r in edits)  # анализ без репы — итог всегда
    commented = post_comment(ctx, key, plan, jira_comment(plan, results), landed)
    report_task(ctx, key, plan, results, commented)
    if not ctx.dry_run:
        from orchestrator.agents.task.wait import remember

        remember(ctx, key, plan.get("needs") or "")  # needs с MR → продолжить, когда их вольют (task_wait)
    status = _status(plan, results, blocked, commented)
    ctx.log.info(f"task {key}: {status}" + (f", вердикт — {plan['verdict']}" if plan.get("verdict") else ""))
    return {
        "ticket": key,
        "status": status,
        "type": plan["type"],
        "verdict": plan.get("verdict", ""),
        "steps": len(plan["steps"]),
        "opened": len({str(r["mr"]) for r in results if r.get("mr")}),  # несколько шагов → один MR
        "needs": plan["needs"],
        "deliverable": plan.get("deliverable", ""),
        "commented": commented,
        "details": results,
    }


def _work(ctx, key: str, plan: dict, code: bool, sid: str, eng) -> tuple[list[dict], str]:
    """Правка по репам | решение анализа по шагам | ничего (продолжение без шагов в работу) → (итог по шагам, сессия)."""
    if code:
        return implement(ctx, key, plan, sid, eng)
    if plan["steps"] and not plan.get("continued"):
        return solve_turn(ctx, key, plan, sid, eng)
    return [], sid


def _status(plan: dict, results: list[dict], blocked: list[dict], commented: bool) -> str:
    """not_done | landed | waiting | needs | answered | commented | nothing."""
    if not_done([r for r in results if r not in blocked], commented):
        return "not_done"  # шаг с репой не сделан (красная, не запушено, кодер пропустил)
    if any(r.get("mr") for r in results):
        return "landed"
    if blocked:
        return "waiting"  # шаги ждут своего (сборки, мержа)
    if plan.get("needs") and not plan["steps"]:
        return "needs"  # начать нельзя: план без шагов, чего не хватает — в тикете
    if plan.get("verdict"):
        return "answered"
    return "commented" if commented else "nothing"


def _resume_instead_of_land(ctx, key: str, request: str) -> dict:
    """Посадка по патчу невозможна (задача изменилась / патча нет) — полное продолжение задачи в очередь work."""
    from orchestrator.agents.work import queue
    from orchestrator.agents.open_items import RESUME_KIND

    ctx.log.info(f"task {key}: посадка по патчу невозможна (задача изменилась / нет патча) — полное продолжение")
    queue.enqueue(
        ctx, RESUME_KIND, f"{key}@open:{int(time.time())}", {"ticket": key, "request": request, "source": "auto"}
    )
    return {"ticket": key, "status": "resumed_in_work", "fallback": RESUME_KIND}


def _continue_plan(ctx, key: str, plan: dict, tk: dict, opts: dict) -> list[dict]:
    """Продолжение прошлого плана: шаги, всё ещё ждущие своего (сборки, мержа), — в итог с причиной, остальные — в
    работу; просьба и тред — в контекст плана. → заблокированные шаги."""
    blocked, todo = [], []
    for st in plan["steps"]:
        why = still_blocked(ctx, st)
        if why:
            # путь к патчу — в статус: иначе следующий прогон (verify добавили) делал правку заново (ревью 26.11)
            blocked.append({**st, "status": why + (f"; патч правки: {st['patch']}" if st.get("patch") else "")})
        else:
            todo.append(st)
    plan["steps"] = todo
    if opts["request"]:
        who = "Авто-шаг оркестратора (не просьба владельца)" if opts["auto"] else "Просьба владельца сейчас"
        plan["context"] = f"{plan.get('context') or ''}\n{who}: {opts['request']}".strip()
        if tk.get("thread"):
            plan["context"] += "\n" + prompts.render("task.thread", thread=tk["thread"]).strip()
    ctx.log.info(
        f"task {key}: продолжение без нового плана — шагов {len(plan['steps'])}"
        + (f", заблокировано {len(blocked)}: {blocked[0]['status']}" if blocked else "")
    )
    return blocked


def _fill_repos(plan: dict) -> bool:
    """Правка: шаг без репы — в репе соседнего шага (предыдущего, для первых — первого с репой), а не выброшен:
    планировщик часто ставит repo только первому шагу (ADAS-54796: доки туториала и user guide в той же appware не
    дошли до кодера — в MR только пример). → это правка кода (иначе — анализ / без реп)."""
    from orchestrator.agents.task.plan import repo_path

    for st in plan["steps"]:  # и в сохранённом плане продолжения: «репа — пояснение» уже записан там
        st["repo"] = repo_path(st["repo"])
    code = [s for s in plan["steps"] if s["repo"]]
    if plan["type"] == "analysis" or not code:
        return False
    last = code[0]["repo"]
    for st in plan["steps"]:
        if st["repo"]:
            last = st["repo"]
        else:
            st["repo"] = last
    return True
