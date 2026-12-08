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
import hashlib
import re
import os
import subprocess
import time
from orchestrator.core import ForEach, registry
from orchestrator.services.disclosure import role_of
from orchestrator.services.vcs.repo import dry_patch, land_check, save_patch, stage_all
from orchestrator.services.vcs.repo import ensure_repo, fresh_worktree
from orchestrator.agents import prompts, work
from orchestrator.agents.taskctx import (
    READER,
    lockdir,
    repo_dir,
    save_session,
    session_key,
    task_session,
    tracedir,
    workspace,
)
from orchestrator.services.vcs.repo import git_out as _git
from orchestrator.services.vcs.repo import red_excerpt  # noqa: F401 — разбор лога сборки (общий с MCP)
from orchestrator.services.bags.passports import compact_passports  # noqa: F401
from orchestrator.services.bags.passports import passports as _bag_passports
from orchestrator.services.bags.passports import prefetch as _prefetch_bags
from orchestrator.agents.task.render import (  # noqa: F401 — тексты задачи для людей (agents/task/render)
    step_labels,
    plan_text,
    mr_body,
    jira_comment,
)
from orchestrator.agents.task.plan import (  # noqa: F401 — реэкспорт для тестов и inbox
    _comments,
    _remember_plan,
    _runbook_index,
    _stale_blocks,
    _turn,
    continuation,
    landable,
    open_mrs_block,
    plan_turn,
    solve_turn,
    still_blocked,
)
from orchestrator.agents.task.land import (  # noqa: F401 — реэкспорт для тестов и inbox
    _apply_saved,
    _checkout,
    _discard,
    _land,
    aw_gate_local,
    implement,
    overlaps,
    stack_base,
)


def _ticket(ctx, key: str) -> dict:
    """Тикет целиком (summary/status/description + комменты с авторами) или {key} без Jira."""
    jira = ctx.services.jira
    try:
        return {**jira.issue(key), "key": key}
    except Exception as e:  # noqa: BLE001 — без Jira агент сам сходит jira_issue
        ctx.log.info(f"task {key}: jira недоступна ({type(e).__name__})")
        return {"key": key, "_unread": f"{type(e).__name__}: {e}"[:160]}


_MENTIONED = re.compile(r"\bmentioned this issue in \[")


def _start_ticket(ctx, key: str, tk: dict) -> None:
    """Задачу взяли в работу — тикет из бэклога / «Сделать» в «В работе» (рамка ticket_status). 04.12 ADAS-55514: MR
    влиты, вердикт сдан, а тикет всё ещё Backlog — чат по статусу решил «работа не велась»."""
    from orchestrator.core import autonomy

    cat = (tk.get("status_category") or "").lower()
    if cat != "new" and (tk.get("status") or "").strip().lower() not in ("backlog", "бэклог", "сделать", "to do"):
        return
    if not autonomy.does(ctx, "ticket_status", True):
        return
    target = ctx.settings.get("task.in_progress_status", "В работе")
    try:
        ctx.effect(
            "transition jira",
            key,
            lambda: ctx.services.jira.transition(key, target),
            audit="jira.transition",
            detail=f"{tk.get('status') or '?'} → {target}",
        )
    except Exception as e:  # noqa: BLE001 — статус — любезность: задачу делаем и без него
        ctx.log.warn(f"task {key}: в «{target}» не перевёл ({type(e).__name__}: {str(e)[:120]})")


def _task_sig(tk: dict) -> str:
    """Что задаёт задачу: заголовок, описание и комментарии людей (подписанные ответы ассистента — нет, автор не важен:
    бот пишет от имени исполнителя). Не изменилось — прошлый план годится для продолжения."""
    # 04.12 ADAS-52487: «GitLab Robot: mentioned this issue in commit/MR» — след моих же пушей; считался изменением
    # задачи, и продолжение после «ждём сборку» строило новый план — модель заново делала правку adcu (~37 мин)
    human = [b for c in tk.get("comments") or [] if not role_of(b := c.get("body") or "") and not _MENTIONED.search(b)]
    raw = "\x1f".join([tk.get("summary", "") or "", tk.get("description", "") or "", *human])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def select_tickets(ctx, _p):
    """Тикеты к работе: явные (task.tickets), каждый целиком (с комментами) — для промпта анализа.
    Ручной режим по JQL убран 27.11 (ревью): ни одна джоба его не звала, задачи идут из чата и очереди work."""
    explicit = str(ctx.settings.get("task.tickets", "") or "")
    keys = [k for k in explicit.replace(",", " ").split() if k]
    if not keys:
        ctx.log.info("task: тикет не указан — task.tickets в settings")
    return [_ticket(ctx, k) for k in keys]


def own_last_comment(ctx, key: str) -> str:
    """id последнего комментария тикета, если он — наш итог задачи (подпись ассистента задачи): тогда итог
    повторного прогона обновляет его, а не плодит новые. После него кто-то писал — пишем новым (ответ на
    новое — новым сообщением)."""
    jira = ctx.services.jira
    try:
        cs = jira.comments_full(key)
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
        elif not str(r.get("status", "")).startswith("dry:") and not _is_publish_skip(r.get("status", "")):
            # публикацию оркестратор выполняет сам (этот recap и есть jira_comment) — не «не попало»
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


def task_one(ctx, ticket):
    """Тикет → анализ и план → правка по шагам → MR → ответ в тикет (под acting-гейтом). Цепочка ходов —
    под локом сессии задачи (архитектура c)."""
    from orchestrator.core.slots import session_chain

    key = (ticket.get("key") or ticket.get("id")) if isinstance(ticket, dict) else str(ticket)
    with session_chain(session_key(ticket=key), lockdir(ctx)):
        return _task_one(ctx, ticket)


def _task_one(ctx, ticket):
    """Задача по тикету: чтение → план (или продолжение прошлого) → правка по репам / решение анализа → итог в
    тикет и строка мне. ticket — ключ или задание {key, request, thread, change, source, land_only}."""
    key, tk, opts, sig = _read_task(ctx, ticket)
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
    _start_ticket(ctx, key, tk)
    blocked: list[dict] = []
    if plan:
        sid = task_session(ctx, skey, eng)
        blocked = _continue_plan(ctx, key, plan, tk, opts)
    else:
        plan, sid = plan_turn(ctx, tk, task_session(ctx, skey, eng), eng)
    plan["summary"] = tk.get("summary", "")
    code = _fill_repos(plan)
    ctx.log.info(f"task {key}: {plan['type']}, шагов {len(plan['steps'])}\n" + plan_text(plan["steps"]))
    if code:
        results, sid = implement(ctx, key, plan, sid, eng)
    elif plan["steps"] and not plan.get("continued"):
        results, sid = solve_turn(ctx, key, plan, sid, eng)
    else:
        results = []
    results += blocked
    # шаги одной репы садятся одной правкой и несут один статус — строка на репу, не на шаг (01.12: «не пушу» ×5)
    for line in dict.fromkeys(f"task {key} / {r['repo']}: {r.get('status', '?')}" for r in results):
        ctx.log.info(line)
    _save_task_session(ctx, skey, sid, eng)
    if not ctx.dry_run and (sid or plan.get("continued")):
        _remember_plan(ctx, key, plan, results, sig)
    plan["jira_comment"] = recap(ctx, key, plan, results, sid, eng)
    commented = _post_comment(ctx, key, plan, jira_comment(plan, results))
    _report_task(ctx, key, plan, results, commented)
    if not ctx.dry_run:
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


def _read_task(ctx, ticket) -> tuple[str, dict, dict, str]:
    """Ключ или задание → (ключ, тикет с просьбой и тредом, опции задания, подпись тикета до просьбы)."""
    job = ticket if isinstance(ticket, dict) else {}
    if job:
        key = job.get("key") or job.get("id")
        tk = job if "comments" in job else _ticket(ctx, key)
    else:
        key, tk = str(ticket), _ticket(ctx, str(ticket))
    if tk.get("_unread"):
        # 26.11 (ревью сессий ADAS-55324 21.11): Jira лежала — два плана по 14–22 мин вслепую, оба в мусор на URLError.
        # Сеть — не попытка задачи: очередь вернёт задачу без счёта (inbox/queue._network)
        raise ConnectionError(f"{key}: тикет не прочитан ({tk['_unread']}) — задачу не планирую вслепую")
    opts = {
        "request": (job.get("request") or "").strip(),
        "change": bool(job.get("change")),
        # 26.11 (ревью сессий ADAS-55515): авто-шаг и «дождались» подавались как слова владельца — модель сузила
        # объём тикета «по указанию владельца», которого не было
        "auto": job.get("source") == "auto",
        "land_only": bool(job.get("land_only")),
    }
    sig = _task_sig(tk)  # до просьбы из чата: она — повод продолжить, а не изменение задачи
    if opts["request"]:  # просьба из чата («тег выпустил — продолжай») — свежее всех комментариев тикета
        author = (
            "оркестратор (авто-шаг, НЕ слова владельца; объём тикета не меняет)"
            if opts["auto"]
            # 03.12 ADAS-55753: просьба «проанализируй новые результаты» шла последней строкой после трёх прошлых
            # выводов оркестратора — модель повторила вчерашний разбор. Просьба и тред новее: прошлые выводы — не ответ
            else "владелец задачи (Mattermost, сейчас — новее всех комментариев выше, "
            "включая прошлые выводы оркестратора)"
        )
        tk = {**tk, "comments": [*(tk.get("comments") or []), {"author": author, "body": opts["request"]}]}
    thread = (job.get("thread") or "").strip()
    if thread and not opts["auto"]:
        tk = {**tk, "thread": thread}
    return key, tk, opts, sig


def _resume_instead_of_land(ctx, key: str, request: str) -> dict:
    """Посадка по патчу невозможна (задача изменилась / патча нет) — полное продолжение задачи в очередь work."""
    from orchestrator.agents.inbox import queue
    from orchestrator.agents.care.tickets.open_items import RESUME_KIND

    ctx.log.info(f"task {key}: посадка по патчу невозможна (задача изменилась / нет патча) — полное продолжение")
    queue.enqueue(
        ctx, RESUME_KIND, f"{key}@open:{int(time.time())}", {"ticket": key, "request": request, "source": "auto"}
    )
    return {"ticket": key, "fallback": RESUME_KIND}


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


def _save_task_session(ctx, skey: str, sid: str, eng) -> None:
    if not sid:
        return
    if ctx.dry_run:  # сессию с откатанной правкой в ledger не пишем — только транскрипт
        eng.dump_session(sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-task-{ctx.run_id}.md"))
        ctx.log.info(f"[dry] сессия {eng.name} {sid}")
    else:
        save_session(ctx, skey, sid, "task", eng)


def _post_comment(ctx, key: str, plan: dict, comment: str) -> bool:
    """Итог задачи в тикет — на месте прошлого своего комментария, а не новым. → ушёл ли."""
    if not comment:
        return False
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
        if prev and not bare:
            jira.update_comment(key, prev, comment)
        else:
            jira.add_comment(key, comment)
        return True

    return bool(
        ctx.effect(
            "comment jira",
            key,
            post,
            audit="jira.comment",
            detail=lambda _r: ("обновлён итог задачи: " if prev else "итог задачи: ") + comment[:120],
        )
    )


# статус шага с репой, который не сделан. 22.11 (ревью сессий ADAS-55324): «кодер не отчитался» / «пропущен» молча
# закрывались как сделанные
_NOT_DONE = (
    "красн",
    "не удался",
    "не запушено",
    "нет чекаута",
    "не отчитался",
    "пропущен",
    "на паузе",
    "всё ещё",
    "ждём сборку",
)

# шаг-«публикация/действие вовне»: модель не может сама запостить в тикет/тред или пингануть — это делает
# оркестратор (jira_comment) или человек (согласование). Такой «пропущен» — не провал работы: публикацию
# оркестратор выполняет сам (commented), а ожидание согласования идёт через needs/open-items, не как «не сделано».
_PUBLISH_SKIP = (
    "нет инструмента публикации",
    "действие вовне",
    "публикует его оркестратор",
    "вынесено в jira_comment",
)


def _is_publish_skip(status) -> bool:
    s = str(status or "").lower()
    return any(m in s for m in _PUBLISH_SKIP)


def _report_task(ctx, key: str, plan: dict, results: list[dict], commented: bool) -> None:
    """Одна строка в канал на задачу: MR — по разу (подпункты одной репы — один MR), несделанное — по репе один раз,
    в той же строке (15.11: «!182, !182, !182…» и отдельное «❗ к тебе» на каждый подпункт — спам)."""
    done_mrs = list(dict.fromkeys(str(r["mr"]) for r in results if r.get("mr")))
    failed: dict[str, str] = {}
    for r in results:
        st = str(r.get("status", ""))
        if commented and _is_publish_skip(st):
            continue  # публикацию в тикет оркестратор сделал сам — это не «не сделано»
        if r.get("repo") and any(w in st for w in _NOT_DONE):
            failed.setdefault(r["repo"].rsplit("/", 1)[-1], st)
    if ctx.dry_run or not (commented or failed):
        return
    line = (
        (f"вердикт: {plan['verdict'][:200]}; " if plan.get("verdict") else "")
        + ("комментарий в задаче" if commented else "в задачу не писал")
        + (f"; MR: {', '.join(done_mrs)}" if done_mrs else "")
    )
    if failed:
        line = "❗ к тебе: " + line + "; не сделано: " + "; ".join(f"{repo} — {st}" for repo, st in failed.items())
    ctx.report(key, line, once=f"task:{key}:{'|'.join(done_mrs)}:{'|'.join(failed)}")


def report(ctx, results):
    results = [r for r in results if r]
    s = {k: sum(r.get(k, 0) for r in results) for k in ("steps", "opened")}
    ctx.log.info(f"task готово: тикетов={len(results)} шагов={s['steps']} MR={s['opened']}")
    return {"tickets": len(results), **s, "details": results}


task = registry.pipeline(
    "task",
    [
        select_tickets,
        ForEach(task_one, on_error="collect"),
        report,
    ],
)
