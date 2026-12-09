"""Задания очереди work от чата: задача по тикету, дайджест и описание MR по команде. Итог — по адресу просьбы
(payload["to"]: тред MM или тред MR GitLab, agents/shared/status)."""

from __future__ import annotations

from orchestrator.core.services import identity

from orchestrator.agents.work import queue
from orchestrator.agents.shared import status
from orchestrator.agents.shared.act import TASK_KIND
from orchestrator.agents.chat.actions import _mr_link
from orchestrator.agents.chat.mm_base import query_of, short, root_of

DESCRIBE_KIND = "chat.describe"
DIGEST_KIND = "chat.digest"


@queue.handler(DESCRIBE_KIND)
def run_describe(ctx, p) -> dict:
    from orchestrator.agents.precheck.check import describe

    text = describe(ctx, p["mr"])
    return {"to": status.key(p["to"]), "chars": status.finish(ctx, p["to"], text)}


@queue.handler(DIGEST_KIND)
def run_digest(ctx, p) -> dict:
    """«@qwen digest»: тот же дайджест, что утром (сбор, статусы задач, текст), — ответом сюда, не в канал."""
    from orchestrator.agents.reports.digest import _collect, compose, narrate

    text, _ = compose(ctx, narrate(ctx, _collect(ctx)))
    return {"to": status.key(p["to"]), "chars": status.finish(ctx, p["to"], text)}


def _request_with_thread(ctx, msg) -> str:
    """Просьба + мои уточнения в том же треде ПОСЛЕ неё (до старта/повтора хода): «тут предлагаю переводить
    tsr/tlr на контейнер…» без @qwen раньше не доходило до задачи (ADAS-52487)."""
    query = query_of(ctx, msg)
    mm = ctx.services.mattermost
    root = root_of(msg)
    try:
        posts = mm.thread(root)
    except Exception:  # noqa: BLE001
        return query
    from orchestrator.core.services.disclosure import is_ai

    me = getattr(mm.me(), "username", "")
    t0 = next((p["at"] for p in posts if p["post_id"] == msg["post_id"]), 0)
    extra = [
        p["text"].strip()
        for p in posts
        if p["at"] > t0 and (not me or p.get("author") == me) and not is_ai(p["text"]) and "@qwen" not in p["text"]
    ]
    if not extra:
        return query
    return query + "\n\nУточнения владельца в треде (после просьбы):\n" + "\n".join(f"- {x}" for x in extra)


def _thread_before(ctx, msg) -> str:
    """Тред ДО просьбы — всех участников, с вложениями («📎 имя (размер, id)» — скачать: mm_download), последние
    сообщения в пределах task.thread_chars. 03.12 ADAS-55753: «проанализируй результаты тимура» — таблица, архив
    perf и флеймграфы Тимура были в треде выше просьбы, а задача получила одну строку просьбы и пересчитала старые
    замеры 17.11/24.11 из тикета: «замеров после дедупликации нет»."""
    from orchestrator.agents.chat.mm_context import attached
    from orchestrator.core.services.disclosure import is_ai

    root = root_of(msg)
    if not root or root == msg.get("post_id"):
        return ""
    try:
        posts = ctx.services.mattermost.thread(root)
    except Exception as e:  # noqa: BLE001 — без треда задача всё равно идёт по просьбе
        ctx.log.info(f"task: тред {root} не прочитан ({type(e).__name__})")
        return ""
    t0 = next((p["at"] for p in posts if p["post_id"] == msg["post_id"]), None)
    before = [p for p in posts if p["post_id"] != msg["post_id"] and (t0 is None or p["at"] < t0)]
    before = before[-int(ctx.settings.get("task.thread_posts", 40)) :]
    per = int(ctx.settings.get("task.thread_post_chars", 3000))
    rows = []
    for p in before:
        text = (p.get("text") or "").strip()
        who = "ассистент" if is_ai(text) else p.get("author", "?")
        body = text if len(text) <= per else text[:per] + f" …[обрезано: {per} из {len(text)}]"
        rows.append(f"{who}: {body}{attached(p)}")
    out = "\n\n".join(rows)
    cap = int(ctx.settings.get("task.thread_chars", 15000))
    return "…" + out[-cap:] if len(out) > cap else out


def _done(r: dict) -> bool:
    return bool(r.get("mr")) or str(r.get("status") or "").startswith(("запушено", "dry"))


def _task_summary(key: str, details: list[dict], commented: bool = True) -> str:
    """Итог задачи в тред — коротко: MR по репам и сколько правок в каждом, что не сделано и почему (по репам).
    Список шагов (1.1…1.11) — в описании MR и комментарии тикета; в треде он дублировал (просьба 16.11).
    26.11 (ревью сессий): «не сделано: 9 — подробности в тикете», а в тикет ничего не ушло, и причины («нет
    чекаута», «нет verify») владелец искал в Jira — теперь причины здесь, ссылка — только если комментарий ушёл."""
    mrs, skipped, why = {}, 0, {}
    for r in details:
        if r.get("mr") and _done(r):
            mrs[r["mr"]] = mrs.get(r["mr"], 0) + 1
        elif r.get("repo") and not _done(r):
            skipped += 1
            why.setdefault(r["repo"].rsplit("/", 1)[-1], str(r.get("status") or "не сделан")[:140])
    if mrs:
        head = f"{key} — MR: " + ", ".join(f"{_mr_link(m)} ({n} {_plural(n)})" for m, n in mrs.items())
    else:
        head = f"{key} — MR не открыты"
    if not skipped:
        return head
    reasons = "; ".join(f"{repo} — {st}" for repo, st in why.items())
    link = f" (итог — в [тикете]({identity.jira_url().rstrip('/')}/browse/{key}))" if commented else ""
    return head + f"; не сделано: {skipped} — {reasons}{link}"


def _plural(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "правка"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return "правки"
    return "правок"


@queue.handler(TASK_KIND)
def run_task(ctx, p) -> dict:
    """Задание task.run: пайплайн task по тикету (те же код и промпты, что `orc run task --ticket`), итог — по адресу
    просьбы: коротко — MR по репам, сколько правок, что ждём. Просьба из MM без текста — из треда (с уточнениями)."""
    from orchestrator.agents.task import task_one

    key, to = p["ticket"], p["to"]
    msg = to.get("mm")
    req = p.get("request") or (_request_with_thread(ctx, msg) if msg else "")
    thread = p.get("thread") or (_thread_before(ctx, msg) if msg else "")
    task = {"id": key, "request": req, "change": bool(p.get("change")), "thread": thread}
    out = task_one(ctx, task) or {}
    details = out.get("details") or []
    if any(r.get("repo") for r in details):
        text = _task_summary(key, details, bool(out.get("commented")))
        if out.get("needs"):  # шаг отложен до зависимости (MR/тег) — одна строка
            text += f"\nждём: {short(out['needs'], 200)}"
    else:
        # итог — сюда же, в тред, где просили: вывод и вопросы, чтобы доуточнить здесь и продолжить
        # (раньше — «итог в комментарии тикета», а вопросы сессии до треда не доходили; ADAS-52487)
        parts = [f"{key}: шагов с правками нет."]
        if out.get("deliverable") or out.get("verdict"):
            parts.append(f"Вывод: {(out.get('verdict') or out.get('deliverable'))[:1200]}")
        if out.get("needs"):
            parts.append(f"Нужно уточнить: {out['needs'][:1500]}")
        url = f"{identity.jira_url().rstrip('/')}/browse/{key}"
        if out.get("commented"):
            parts.append(
                f"Вывод и вопросы — в [комментарии тикета]({url}). Доуточни там комментарием — подхвачу и "
                f"продолжу; или здесь: `@qwen продолжи {key}: …`"
            )
        else:
            parts.append(f"Комментарий в тикет не ушёл. Доуточни здесь: `@qwen продолжи {key}: …`")
        text = "\n\n".join(parts)
    status.finish(ctx, to, text)
    return {"to": status.key(to), "ticket": key, "opened": out.get("opened", 0)}
