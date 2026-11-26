"""task — задача из Jira → план → решение по плану → ответ в тикет (и MR, если это правка).

Два хода ОДНОЙ сессии задачи (ledger opencode.session.<тикет>; дальше по ней же идут ревью и CI):
1. ПЛАН (orc-reader: read/grep, git на чтение, MCP gitlab/jira/bags, рунбуки) — вся подготовка:
   type (analysis/bugfix/feature), deliverable, context (опорные факты, проверенные по источнику:
   сборки бэгов, версии, окна, path:line), steps [{do, done_when, repo/title/test для правки}], needs.
   Граница: «что, где и с чем сравнивать» — здесь; метрики и выводы — во втором ходе.
   Начать нельзя — steps пустой, jira_comment о том, чего не хватает.
2. РЕШЕНИЕ по плану:
   - analysis → solve (orc-reader): {steps: [{n, result, evidence}], verdict, jira_comment}. Шаги без
     result/evidence — реплика «доделай» той же сессией (task.max_nudges, по умолчанию 1); не закрылось —
     в ответ строкой «Не сделано».
   - bugfix/feature → implement (orc-dev) — ОДИН ход на все шаги с репой: чекауты готовы до хода →
     {addressed, skipped, jira_comment}; приземление — по каждой репе отдельно.

Страховка — в оркестраторе: ветка — MR задачи в репе (если есть) или новая orc/<тикет>; pre-commit
(стиль, не блокирует) → сборка+тесты (без зелёной нет пуша) → коммит, push, MR. Ответ в тикет —
jira_comment + ссылки на MR. dry (--dry-live): правка — патчем в traces, чекаут откатывается,
комментарий и MR — в лог/traces, наружу ничего, сессия в ledger не пишется."""

from __future__ import annotations
from orchestrator import paths
import hashlib
import os
import re
import subprocess
import time
from contextlib import ExitStack
from orchestrator.core import Filter, ForEach, Limit, Produce, registry
from orchestrator.services import units
from orchestrator.services.disclosure import role_of
from orchestrator.services.vcs.repo import (
    discard,
    dry_patch,
    land_check,
    last_build_log,
    last_build_log_path,
    save_patch,
    stage_all,
)
from orchestrator.services import identity
from orchestrator.services.vcs.repo import ensure_repo, fresh_worktree, repo_lock
from orchestrator.agents import prompts, work
from orchestrator.agents.taskctx import (
    handoff_note,
    DEV,
    READER,
    engine,
    lockdir,
    repo_dir,
    repo_dir_for,
    resumed,
    save_session,
    session_key,
    task_session,
    tracedir,
    workspace,
)
from orchestrator.services.vcs.repo import git_out as _git
from orchestrator.services.vcs.repo import red_excerpt  # noqa: F401 — разбор лога сборки (общий с MCP)
from orchestrator.agents.bag_facts import BAG as _BAG  # noqa: F401 — бэги задачи (agents/bag_facts)
from orchestrator.agents.bag_facts import compact_passports  # noqa: F401
from orchestrator.agents.bag_facts import passports as _bag_passports
from orchestrator.agents.bag_facts import prefetch as _prefetch_bags
from orchestrator.agents.task_render import (  # noqa: F401 — тексты задачи для людей (agents/task_render)
    step_labels,
    plan_text,
    mr_body,
    _OWN_INFRA,
    _public_status,
    jira_comment,
)
from orchestrator.agents.task.plan import (  # noqa: F401 — план и продолжение (реэкспорт)
    _BLOCK_HEAD,
    _PATCH,
    _ROOT,
    _SHA,
    _comments,
    _ctx_text,
    _dedupe_blocks,
    _landed,
    _plan_path,
    _remember_plan,
    _runbook_index,
    _solve_parse,
    _stale_blocks,
    _title_key,
    _turn,
    _unclosed,
    _where,
    continuation,
    open_mrs_block,
    plan_turn,
    solve_turn,
    still_blocked,
)
from orchestrator.agents.task.land import (  # noqa: F401 — правка и посадка (реэкспорт)
    GATE_LOCAL,
    INFRA,
    STAGE_GATE,
    _PATH,
    _apply_saved,
    _checkout,
    _discard,
    _land,
    _pick,
    aw_gate_local,
    implement,
    infra,
    overlaps,
    stack_base,
)


def _ticket(ctx, key: str) -> dict:
    """Тикет целиком (summary/status/description + комменты с авторами) или {key} без Jira."""
    jira = ctx.services.jira
    try:
        if hasattr(jira, "issue"):
            return {**jira.issue(key), "key": key}
    except Exception as e:  # noqa: BLE001 — без Jira агент сам сходит jira_issue
        ctx.log.info(f"task {key}: jira недоступна ({type(e).__name__})")
        return {"key": key, "_unread": f"{type(e).__name__}: {e}"[:160]}
    return {"key": key}


DEFAULT_JQL = 'assignee = currentUser() AND status = "In Progress" ORDER BY updated DESC'


def _signature(tk: dict) -> str:
    """Состояние тикета для дедупа: статус + описание + комменты НЕ исполнителя. Свой ответ в тикет
    подпись не меняет — иначе демон гонял бы тикет по кругу."""
    me = tk.get("assignee", "")
    others = [c for c in tk.get("comments") or [] if c.get("author") != me]
    raw = f"{tk.get('status', '')}|{tk.get('description', '')}|{len(others)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _seen_key(tk: dict) -> str:
    return f"{tk['key']}@{_signature(tk)}"


def _task_sig(tk: dict) -> str:
    """Что задаёт задачу: заголовок, описание и комментарии людей (подписанные ответы ассистента — нет, автор не важен:
    бот пишет от имени исполнителя). Не изменилось — прошлый план годится для продолжения."""
    human = [c.get("body") or "" for c in tk.get("comments") or [] if not role_of(c.get("body") or "")]
    raw = "\x1f".join([tk.get("summary", "") or "", tk.get("description", "") or "", *human])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


@registry.agent("task.select")
def select_tickets(ctx, _p):
    """Тикеты к работе: явные (--ticket → task.tickets) или по JQL (task.jql; деф. мои In Progress).
    Каждый — целиком (с комментами): по ним дедуп и промпт анализа."""
    explicit = str(ctx.settings.get("task.tickets", "") or "")
    keys = [k for k in explicit.replace(",", " ").split() if k]
    targeted = bool(keys)
    if not targeted:
        try:
            rows = ctx.services.jira.search(ctx.settings.get("task.jql", DEFAULT_JQL), limit=20)
            keys = [r["key"] for r in rows]
        except Exception as e:  # noqa: BLE001
            ctx.log.info(f"task: jira недоступна ({type(e).__name__}) — нечего брать")
            return []
    out = []
    for k in keys:
        tk = _ticket(ctx, k)
        out.append({**tk, "targeted": targeted, "seen": ctx.ledger.done("task_seen", _seen_key(tk))})
    ctx.log.info(f"task: тикетов {len(out)}, новых {sum(1 for t in out if not t['seen'])}")
    return out


def own_last_comment(ctx, key: str) -> str:
    """id последнего комментария тикета, если он — наш итог задачи (подпись ассистента задачи): тогда итог
    повторного прогона обновляет его, а не плодит новые. После него кто-то писал — пишем новым (ответ на
    новое — новым сообщением)."""
    jira = ctx.services.jira
    try:
        cs = jira.comments_full(key) if hasattr(jira, "comments_full") else []
    except Exception:  # noqa: BLE001
        return ""
    last = (cs or [{}])[-1] if cs else {}
    return str(last.get("id") or "") if role_of(str(last.get("body") or "")) == "task" else ""


def _step_no(r: dict, n: int) -> int:
    """Номер шага в ПОЛНОМ плане: у шагов продолжения — i (место в плане), иначе n / позиция."""
    return r["i"] + 1 if isinstance(r.get("i"), int) else r.get("n", n)


def recap(ctx, key: str, plan: dict, results: list[dict], sid, eng) -> str:
    """Черновик ответа модель пишет до сборки и push. Если часть шагов в MR не попала — короткий ход в той же
    сессии: переписать ответ по фактам приземления (ADAS-52713: «DA читает host_lane.valid», а navigation
    красная и не запушена). Нечего переписывать или ход не удался — черновик как есть (раздел «Не сделано»
    код всё равно добавит)."""
    draft = str(plan.get("jira_comment") or "").strip()
    labels = step_labels(plan.get("all_steps") or plan.get("steps") or results)
    landed, missed = [], []
    for n, r in enumerate(results, 1):
        if not r.get("repo"):
            continue
        lab = labels.get(_step_no(r, n), n)
        if r.get("mr"):
            landed.append(f"- {r['repo']} — {r['mr']} — {lab}: {str(r.get('summary') or r.get('action') or '')[:200]}")
        elif not str(r.get("status", "")).startswith("dry:"):
            missed.append(f"- {r['repo']} — {lab}: {r.get('status') or 'не сделан'}")
    if not draft or not missed or not sid or ctx.dry_run:
        return draft
    # чистая сессия: черновик и факты приземления — в промпте; история задачи для пересказа не нужна (аудит 21.11)
    data, _ = _turn(
        ctx,
        prompts.render("task.recap", draft=draft, landed="\n".join(landed) or "(ничего)", missed="\n".join(missed)),
        sid="",
        agent=READER,
        tag="recap",
        eng=eng,
    )
    text = str(data.get("jira_comment") or "").strip()
    if text:
        ctx.log.info(f"task {key}: ответ в тикет переписан по фактам приземления ({len(missed)} не попало)")
    return text or draft


@registry.agent("task.run")
def task_one(ctx, ticket):
    """Тикет → анализ и план → правка по шагам → MR → ответ в тикет (под acting-гейтом). Цепочка ходов —
    под локом сессии задачи (архитектура c)."""
    from orchestrator.core.slots import session_chain

    key = (ticket.get("key") or ticket.get("id")) if isinstance(ticket, dict) else str(ticket)
    with session_chain(session_key(ticket=key), lockdir(ctx)):
        return _task_one(ctx, ticket)


def _task_one(ctx, ticket):
    if isinstance(ticket, dict):
        key = ticket.get("key") or ticket.get("id")
        tk = ticket if "comments" in ticket else _ticket(ctx, key)
    else:
        key, tk = str(ticket), _ticket(ctx, str(ticket))
    if tk.get("_unread"):
        # 26.11 (ревью сессий ADAS-55324 21.11): Jira лежала — два плана по 14–22 мин вслепую, оба в мусор на URLError.
        # Сеть — не попытка задачи: очередь вернёт задачу без счёта (inbox/queue._network)
        raise ConnectionError(f"{key}: тикет не прочитан ({tk['_unread']}) — задачу не планирую вслепую")
    request = (ticket.get("request") or "").strip() if isinstance(ticket, dict) else ""
    change = bool(ticket.get("change")) if isinstance(ticket, dict) else False
    # 26.11 (ревью сессий ADAS-55515): авто-шаг и «дождались» подавались как слова владельца — модель сузила объём
    # тикета «по указанию владельца», которого не было
    auto = isinstance(ticket, dict) and ticket.get("source") == "auto"
    author = "оркестратор (авто-шаг, НЕ слова владельца; объём тикета не меняет)" if auto else (
        "владелец задачи (Mattermost, сейчас)")
    sig = _task_sig(tk)  # до просьбы из чата: она — повод продолжить, а не изменение задачи
    if request:  # просьба из чата («тег выпустил — продолжай») — свежее всех комментариев тикета
        tk = {
            **tk,
            "comments": [
                *(tk.get("comments") or []),
                {"author": author, "body": request},
            ],
        }
    skey = session_key(ticket=key)
    eng = engine(ctx, "task")
    tk = {**tk, "bag_passports": _bag_passports(ctx, _prefetch_bags(ctx, tk))}
    plan = continuation(ctx, key, sig, change)
    blocked: list[dict] = []
    if plan:
        sid = task_session(ctx, skey, eng)
        todo = []
        for st in plan["steps"]:
            why = still_blocked(ctx, st)
            if why:
                # путь к патчу — в статус: иначе следующий прогон (verify добавили) делал правку заново (ревью 26.11)
                blocked.append({**st, "status": why + (f"; патч правки: {st['patch']}" if st.get("patch") else "")})
            else:
                todo.append(st)
        plan["steps"] = todo
        if request:
            who = "Авто-шаг оркестратора (не просьба владельца)" if auto else "Просьба владельца сейчас"
            plan["context"] = f"{plan.get('context') or ''}\n{who}: {request}".strip()
        ctx.log.info(
            f"task {key}: продолжение без нового плана — шагов {len(plan['steps'])}"
            + (f", заблокировано {len(blocked)}: {blocked[0]['status']}" if blocked else "")
        )
    else:
        plan, sid = plan_turn(ctx, tk, task_session(ctx, skey, eng), eng)
    plan["summary"] = tk.get("summary", "")
    code = [s for s in plan["steps"] if s["repo"]]
    if plan["type"] != "analysis" and code:
        # правка: шаг без репы — в репе соседнего шага (предыдущего, для первых — первого с репой), а не
        # выброшен: планировщик часто ставит repo только первому шагу (ADAS-54796: доки туториала
        # и user guide в той же appware не дошли до кодера — в MR только пример)
        last = code[0]["repo"]
        for st in plan["steps"]:
            if st["repo"]:
                last = st["repo"]
            else:
                st["repo"] = last
    ctx.log.info(f"task {key}: {plan['type']}, шагов {len(plan['steps'])}\n" + plan_text(plan["steps"]))
    if plan["type"] != "analysis" and code:
        results, sid = implement(ctx, key, plan, sid, eng)
    elif plan["steps"] and not plan.get("continued"):
        results, sid = solve_turn(ctx, key, plan, sid, eng)
    else:
        results = []
    results += blocked
    for r in results:
        ctx.log.info(f"task {key} / {r['repo']}: {r.get('status', '?')}")
    if sid:
        if ctx.dry_run:  # сессию с откатанной правкой в ledger не пишем — только транскрипт
            eng.dump_session(sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-task-{ctx.run_id}.md"))
            ctx.log.info(f"[dry] сессия {getattr(eng, 'name', 'opencode')} {sid}")
        else:
            save_session(ctx, skey, sid, "task", eng)
    if not ctx.dry_run and (sid or plan.get("continued")):
        _remember_plan(ctx, key, plan, results, sig)
    plan["jira_comment"] = recap(ctx, key, plan, results, sid, eng)
    comment = jira_comment(plan, results)
    commented = False
    if comment:
        if ctx.dry_run:
            dest = os.path.join(tracedir(ctx), f"oc-taskjira-{ctx.run_id}.md")
            with open(dest, "w", encoding="utf-8") as f:
                f.write(comment + "\n")
            ctx.log.info(f"[dry] комментарий в {key} → {dest}:\n{comment}")
        prev = own_last_comment(ctx, key)
        jira = ctx.services.jira

        def post():
            # продолжение без хода модели — новым комментарием: update затирал развёрнутый итог прошлого прогона
            # голым списком MR (ревью 26.11)
            bare = plan.get("continued") and not str(plan.get("jira_comment") or "").strip()
            if prev and hasattr(jira, "update_comment") and not bare:
                jira.update_comment(key, prev, comment)  # итог — на месте прошлого своего, а не новым
            else:
                jira.add_comment(key, comment)
            return True

        if ctx.effect(
            "comment jira",
            key,
            post,
            audit="jira.comment",
            detail=lambda _r: ("обновлён итог задачи: " if prev else "итог задачи: ") + comment[:120],
        ):
            commented = True
    # одна строка в канал на задачу: MR — по разу (подпункты одной репы — один MR), несделанное — по репе один
    # раз, в той же строке (15.11: «!182, !182, !182…» и отдельное «❗ к тебе» на каждый подпункт — спам)
    done_mrs = list(dict.fromkeys(str(r["mr"]) for r in results if r.get("mr")))
    failed: dict[str, str] = {}
    for r in results:
        st = str(r.get("status", ""))
        # 22.11 (ревью сессий ADAS-55324): «кодер не отчитался» / «пропущен» молча закрывались как сделанные
        if r.get("repo") and any(
            w in st
            for w in (
                "красн", "не удался", "не запушено", "нет чекаута", "не отчитался", "пропущен", "на паузе", "всё ещё",
                "ждём сборку",
            )
        ):
            failed.setdefault(r["repo"].rsplit("/", 1)[-1], st)
    if not ctx.dry_run and (commented or failed):
        line = (
            (f"вердикт: {plan['verdict'][:200]}; " if plan.get("verdict") else "")
            + ("комментарий в задаче" if commented else "в задачу не писал")
            + (f"; MR: {', '.join(done_mrs)}" if done_mrs else "")
        )
        if failed:
            line = "❗ к тебе: " + line + "; не сделано: " + "; ".join(f"{repo} — {st}" for repo, st in failed.items())
        ctx.report(key, line, once=f"task:{key}:{'|'.join(done_mrs)}:{'|'.join(failed)}")
    if not ctx.dry_run:  # разобрано на этом состоянии тикета — до новых комментов/статуса не трогаем
        ctx.ledger.mark("task_seen", _seen_key(tk))
        from orchestrator.agents.care.tickets.task_wait import remember

        remember(ctx, key, plan.get("needs") or "")  # needs с MR → продолжить, когда их вольют (task_wait)
    if plan.get("verdict"):
        ctx.log.info(f"task {key}: вердикт — {plan['verdict']}")
    return {
        "ticket": key,
        "type": plan["type"],
        "verdict": plan.get("verdict", ""),
        "steps": len(plan["steps"]),
        "opened": len({str(r["mr"]) for r in results if r.get("mr")}),  # несколько шагов → один MR
        "needs": plan["needs"],
        "deliverable": plan.get("deliverable", ""),
        "commented": commented,
        "details": results,
    }


@registry.agent("task.report")
def report(ctx, results):
    results = [r for r in results if r]
    s = {k: sum(r.get(k, 0) for r in results) for k in ("steps", "opened")}
    ctx.log.info(f"task готово: тикетов={len(results)} шагов={s['steps']} MR={s['opened']}")
    return {"tickets": len(results), **s, "details": results}


task = registry.pipeline(
    "task",
    [
        Produce(lambda ctx: None),
        select_tickets,
        Filter(lambda t: t.get("targeted") or not t.get("seen")),
        Limit(lambda ctx: ctx.settings.get("task.max_per_run", 1)),
        ForEach(task_one, on_error="collect"),
        report,
    ],
)
