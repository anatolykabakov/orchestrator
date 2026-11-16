"""inbox/act — общее решение по событию входа и исполнители (MM @qwen, упоминания меня, комментарии Jira).

Решения: answer (ответ сейчас) / fix (правка в моём MR — work.execute: сборка, push) / read (работа на чтение —
беги, CI, код: фоновый ход) / task (задача по моему тикету — пайплайн task) / ticket (новый тикет) / human (к тебе) /
ignore. Модель решает в сессии работы; что разрешено — решает код по автору (policy):
- я (owner): всё (на @qwen ответ есть всегда — это решает сам чат, не политика);
- другой: молчать можно; fix — только MR из выбранной сессии и только мой; task — только мой тикет и одна задача
  из упоминаний на тикет; ticket — к тебе (обязательство от моего имени решаю я).
Адаптеры (mm / mention / jira) — откуда событие и куда ответ; сессию открывают они (их тесты подменяют открытие).
"""

from __future__ import annotations

from ...core.slots import session_chain
from ...services import units
from .. import prompts, work
from ..taskctx import engine, lockdir, open_task_session, save_session
from . import core, queue

VERDICTS = ("answer", "fix", "read", "task", "ticket", "human", "ignore")


def normalize(d: dict) -> dict:
    """Ответ модели → {verdict, reply, task, why}; прежние формы: work + kind fix|read / work + mr → fix."""
    v = str(d.get("verdict") or "").strip()
    if v == "work":
        v = (
            "fix"
            if d.get("kind") == "fix" or (d.get("mr") and d.get("kind") != "read")
            else "task" if d.get("kind") == "task" else "read"
        )
    return {
        "verdict": v if v in VERDICTS else "",
        "reply": str(d.get("reply") or "").strip(),
        "task": str(d.get("task") or "").strip(),
        "why": str(d.get("why") or "").strip(),
        "mr": str(d.get("mr") or "").strip(),
    }


ACTION = {"answer": "answer", "read": "read", "fix": "fix_my_mr", "task": "task_my_ticket", "ticket": "new_ticket"}


def policy(ctx, d: dict, *, owner: bool, mr: dict | None, ticket: str, can_work: bool = True) -> dict:
    """Решение → разрешённое: проверки кодом (мой MR, мой тикет, одна задача на тикет) + рамки автономии
    (core/autonomy: auto / notify — сделать, notify ещё и строкой мне; ask — к тебе; off — ничего).
    Пустой ответ/задание, запрещённое — human с причиной."""
    from ...core import autonomy

    d = dict(d)
    v = d["verdict"]

    def to_human(why: str) -> dict:
        d.update(verdict="human", why=d.get("why") or why)
        return d

    if v == "answer" and not d["reply"] or v in ("fix", "read", "task", "ticket") and not d["task"]:
        return to_human("модель не дала текста")
    if v in ("fix", "read", "task") and not can_work:
        return to_human("режим «только ответы»")
    if v == "fix" and not (mr and mr.get("mine", True)):
        return to_human("правка вне моего MR")
    if v == "task":
        if not ticket or not mine_ticket(ctx, ticket):
            return to_human("задача не по моему тикету")
        if not owner and task_busy(ctx, ticket):
            return to_human(f"по {ticket} уже стоит задача из упоминания")
    if v in ACTION:
        m = autonomy.mode(ctx, ACTION[v], owner)
        if m == "off":
            d.update(verdict="ignore")
        elif m == "ask":
            return to_human(f"по рамкам автономии решаешь ты ({ACTION[v]}): {(d['task'] or d['reply'])[:100]}")
        elif m == "notify":
            d["notify"] = True
    return d


def mine_ticket(ctx, key: str) -> bool:
    jira = ctx.services.jira
    try:
        return (
            bool(jira.search(f"key = {key} AND assignee = currentUser()", limit=1))
            if hasattr(jira, "search")
            else False
        )
    except Exception:  # noqa: BLE001
        return False


TASK_KIND = "task.run"


def task_busy(ctx, ticket: str) -> bool:
    """По тикету уже стоит/идёт задача task.run (любая — моя или из упоминания)."""
    return any(
        w["kind"] == TASK_KIND and w["key"].startswith(f"{ticket}#")
        for st in ("queued", "running")
        for w in ctx.ledger.work_items(st)
    )


def work_prompt(prefix: str, label: str, mr: dict | None, tasks: str, repo) -> str:
    """Ход работы (тот же, что для комментариев Jira): правка в чекауте MR или работа на чтение."""
    where = (
        prompts.render("jira_comments.work_mr", mr=mr["id"], repo=repo, rules=prompts.text("gitlab_comments.fix_rules"))
        if repo is not None
        else prompts.text("jira_comments.work_read")
    )
    return prefix + prompts.render("jira_comments.work", ticket=label, where=where, tasks=tasks)


def done_text(d: dict, mr: dict | None, sha: str, link) -> str:
    """«Сделал: …» + коммит со ссылкой на MR (link(short, url) — формат ссылки источника) + итог анализа."""
    text = f"Сделал: {d['summary'].rstrip('.')}."
    if mr and sha:
        text += f" Коммит `{sha}` в {link(mr['id'].rsplit('/', 1)[-1], mr.get('web_url', ''))}."
    if d.get("result"):
        text += "\n\n" + d["result"].strip()
    return text


def md_link(short: str, url: str) -> str:
    return f"[{short}]({url})" if url else short


def jira_link(short: str, url: str) -> str:
    return f"[{short}|{url}]" if url else short


# --- исполнитель fix / read: очередь work -------------------------------------------------------------------
WORK_KIND = "mm.mention.work"  # вид очереди прежний — уже стоящие задания не теряются


MR_KEYS = ("id", "project", "branch", "target", "title", "web_url", "mine", "sha")


def queue_work(
    ctx,
    key: str,
    *,
    task: str,
    skey: str,
    ticket: str = "",
    mr: dict | None = None,
    msg: dict | None = None,
    gl: dict | None = None,
):
    """Задание fix (mr задан) / read (mr нет) в очередь work; итог — в тред MM (msg) или тред MR (gl)."""
    return queue.enqueue(
        ctx,
        WORK_KIND,
        key,
        {
            "msg": {k: msg.get(k) for k in ("post_id", "channel_id", "root_id", "author", "text")} if msg else None,
            "gl": gl,
            "skey": skey,
            "ticket": ticket,
            "task": task,
            "mr": {k: mr[k] for k in MR_KEYS if k in mr} if mr else None,
        },
    )


def open_session(ctx, eng, skey: str, ticket: str, mr: dict | None) -> tuple[str, str]:
    """Сессия работы для хода: задача / MR — open_task_session (тёплая — дельта, холодная — восстановление
    контекста), иначе — сессия треда как есть. → (sid, префикс промпта)."""
    if mr or ticket:
        return open_task_session(ctx, skey, ticket, mr, "act-ctx", eng=eng)
    return ctx.ledger.get_state(skey, "") or "", ""


def thread_link(ctx, msg: dict) -> str:
    """«[автор в треде](permalink)» — ссылка на сообщение MM для отчётов мне."""
    mm = ctx.services.mattermost
    url = mm.permalink(msg["post_id"]) if hasattr(mm, "permalink") and msg.get("post_id") else ""
    who = msg.get("author", "?")
    return f"[{who} в треде]({url})" if url else f"{who} в треде"


@queue.handler(WORK_KIND)
def run_work(ctx, p) -> dict:
    """Задание fix / read (упоминание, @qwen, @qwen в треде MR): правка в моём MR (сборка, push — work.execute) или работа на чтение — в сессии,
    где его решили; итог — в тред упоминания. Не легло — «❗ к тебе». Сорвался ход — исключение (повтор)."""
    from .mm import _send

    msg, mr, ticket, skey = p.get("msg") or {}, p.get("mr"), p.get("ticket", ""), p["skey"]
    gl_to = p.get("gl")  # правка по «@qwen» в треде MR — итог ответом туда же

    def reply(text: str) -> None:
        if gl_to:
            gl = ctx.services.gitlab
            ctx.effect(
                "gitlab_chat reply",
                f"{gl_to['mr']}#{gl_to['thread']}",
                lambda: gl.reply_thread(
                    gl_to["mr"], gl_to["thread"], text + "\n\n" + getattr(gl, "AGENT_MARK", ""), role="chat"
                ),
                audit="gitlab_chat.reply",
                detail=text[:60],
            )
        else:
            _send(ctx, msg, text)

    def where() -> str:
        return f"[тред {gl_to['mr']}]({(mr or {}).get('web_url', '')})" if gl_to else thread_link(ctx, msg)

    eng = engine(ctx, "chat")
    with session_chain(skey, lockdir(ctx)):
        sid, prefix = open_session(ctx, eng, skey, ticket, mr)
        label = ticket or (mr or {}).get("id", "из треда")

        def message_for(done):
            who = msg.get("author") or "владельца"
            return "fix: " + "; ".join(d["summary"] for d in done.values())[:200] + f" (по просьбе {who})"

        done, skipped, sha, pushed, sid, bad = work.execute(
            ctx,
            eng,
            sid,
            mr,
            lambda repo: work_prompt(prefix, label, mr, f"#1 {p['task']}", repo),
            "mentionwork",
            message_for,
            ns=[1],
        )
        if sid and not ctx.dry_run:
            save_session(ctx, skey, sid, "mentionwork", eng)
    if bad:
        raise RuntimeError("ход работы по упоминанию не разобран — повторю")
    tag = msg.get("post_id") or f"{gl_to['mr']}#{gl_to['thread']}"
    if 1 in done and (not mr or pushed):
        reply(done_text(done[1], mr, sha, md_link))
        units.event(
            ctx.ledger,
            units.unit(mr, ticket),
            "правка" if mr else "разбор",
            f"по просьбе {msg.get('author') or 'владельца'}: {done[1]['summary'][:120]}"
            + (f" (коммит {sha[:9]})" if sha else ""),
            (mr or {}).get("web_url", ""),
            dry=ctx.dry_run,
        )
        return {"post": tag, "done": True, "sha": sha}
    why = skipped.get(1) or ("правка не легла (сборка/проверки)" if 1 in done else "не сделал")
    core.to_human(
        ctx,
        "упоминание" if not gl_to else "правка из треда MR",
        where(),
        f"{p['task'][:100]} — {why}",
        once=f"mention-work:{tag}",
    )
    return {"post": tag, "done": False, "why": why}
