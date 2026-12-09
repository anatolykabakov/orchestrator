"""Чтение задачи: тикет с комментариями, подпись задачи (изменилась ли), просьба и тред из чата, «В работу»."""

from __future__ import annotations
import hashlib
import re
from orchestrator.core.services.disclosure import role_of


def _ticket(ctx, key: str) -> dict:
    """Тикет целиком (summary/status/description + комменты с авторами) или {key} без Jira."""
    jira = ctx.services.jira
    try:
        return {**jira.issue(key), "key": key}
    except Exception as e:  # noqa: BLE001 — без Jira агент сам сходит jira_issue
        ctx.log.info(f"task {key}: jira недоступна ({type(e).__name__})")
        return {"key": key, "_unread": f"{type(e).__name__}: {e}"[:160]}


_MENTIONED = re.compile(r"\bmentioned this issue in \[")


def start_ticket(ctx, key: str, tk: dict) -> None:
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


def read_task(ctx, ticket) -> tuple[str, dict, dict, str]:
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
