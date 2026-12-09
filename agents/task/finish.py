"""Итог задачи: ответ по фактам приземления (recap), комментарий в тикет на месте прошлого, строка мне, сессия."""

from __future__ import annotations
import os
from orchestrator.core.services.disclosure import role_of
from orchestrator.agents.shared import prompts
from orchestrator.agents.shared.session import READER, save_session, tracedir, workspace
from orchestrator.agents.task.plan import turn
from orchestrator.agents.task.render import step_labels


def own_last_comment(ctx, key: str) -> str:
    """id последнего комментария тикета, если он — наш итог задачи (подпись ассистента задачи): тогда итог
    повторного прогона обновляет его, а не плодит новые. После него кто-то писал — пишем новым (ответ на
    новое — новым сообщением)."""
    jira = ctx.services.jira
    try:
        cs = jira.comments_full(key)
    except Exception:  # noqa: BLE001
        return ""
    # служебные «mentioned this issue in commit / MR» интеграции GitLab — не ответ человека: 09.12 ADAS-56201 между
    # итогом и повторным прогоном (рестарт демона) GitLab Robot отметил MR !204, итог прогона «ничего не посадил»
    # ушёл новым комментарием «ни один MR не создан» поверх верного
    people = [c for c in cs or [] if not _robot(c)]
    last = people[-1] if people else {}
    return str(last.get("id") or "") if role_of(str(last.get("body") or "")) == "task" else ""


def _robot(c: dict) -> bool:
    return c.get("login") == "gitlab-integration" or "mentioned this issue in" in str(c.get("body") or "")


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
    data, _ = turn(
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


def save_task_session(ctx, skey: str, sid: str, eng) -> None:
    if not sid:
        return
    if ctx.dry_run:  # сессию с откатанной правкой в ledger не пишем — только транскрипт
        eng.dump_session(sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-task-{ctx.run_id}.md"))
        ctx.log.info(f"[dry] сессия {eng.name} {sid}")
    else:
        save_session(ctx, skey, sid, "task", eng)


def post_comment(ctx, key: str, plan: dict, comment: str, landed: bool = True) -> bool:
    """Итог задачи в тикет — на месте прошлого своего комментария, а не новым. → ушёл ли.
    landed=False — прогон правки ничего не посадил: прошлый свой итог не затираем (09.12 ADAS-56112: ~35 прогонов
    за ночь переписали «CreateNode → RegisterNode» на «в MR ничего не попало», хотя правки были в MR)."""
    if not comment:
        return False
    if ctx.dry_run:
        dest = os.path.join(tracedir(ctx), f"oc-taskjira-{ctx.run_id}.md")
        with open(dest, "w", encoding="utf-8") as f:
            f.write(comment + "\n")
        ctx.log.info(f"[dry] комментарий в {key} → {dest}:\n{comment}")
    prev = own_last_comment(ctx, key)
    if prev and not landed:
        ctx.log.info(f"task {key}: в MR ничего не попало — прошлый итог в тикете не трогаю")
        return False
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


def not_done(results: list[dict], commented: bool) -> dict[str, str]:
    """Несделанное по репе → {репа: статус шага}; публикацию в тикет оркестратор сделал сам — это не «не сделано»."""
    failed: dict[str, str] = {}
    for r in results:
        st = str(r.get("status", ""))
        if commented and _is_publish_skip(st):
            continue
        if r.get("repo") and any(w in st for w in _NOT_DONE):
            failed.setdefault(r["repo"].rsplit("/", 1)[-1], st)
    return failed


def report_task(ctx, key: str, plan: dict, results: list[dict], commented: bool) -> None:
    """Одна строка в канал на задачу: MR — по разу (подпункты одной репы — один MR), несделанное — по репе один раз,
    в той же строке (15.11: «!182, !182, !182…» и отдельное «❗ к тебе» на каждый подпункт — спам)."""
    done_mrs = list(dict.fromkeys(str(r["mr"]) for r in results if r.get("mr")))
    failed = not_done(results, commented)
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
