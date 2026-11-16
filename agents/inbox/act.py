"""inbox/act — общее решение по событию входа и исполнители (MM @qwen, упоминания меня, комментарии Jira).

Решения: answer (ответ сейчас) / fix (правка в моём MR — work.execute: сборка, push) / read (работа на чтение —
беги, CI, код: фоновый ход) / task (задача по моему тикету — пайплайн task) / ticket (новый тикет) / human (к тебе) /
ignore. Модель решает в сессии работы; что разрешено — решает код по автору (policy):
- я (owner): всё; молчать нельзя — на @qwen ответ есть всегда;
- другой: молчать можно; fix — только MR из выбранной сессии и только мой; task — только мой тикет и одна задача
  из упоминаний на тикет; ticket — к тебе (обязательство от моего имени решаю я).
Адаптеры (mm / mention / jira) — откуда событие и куда ответ; сессию открывают они (их тесты подменяют открытие).
"""

from __future__ import annotations

from .. import prompts

VERDICTS = ("answer", "fix", "read", "task", "ticket", "human", "ignore")


def normalize(d: dict) -> dict:
    """Ответ модели → {verdict, reply, task, why}; прежние формы: work + kind fix|read / work + mr → fix."""
    v = str(d.get("verdict") or "").strip()
    if v == "work":
        v = "fix" if d.get("kind") == "fix" or (d.get("mr") and d.get("kind") != "read") else \
            "task" if d.get("kind") == "task" else "read"
    return {"verdict": v if v in VERDICTS else "", "reply": str(d.get("reply") or "").strip(),
            "task": str(d.get("task") or "").strip(), "why": str(d.get("why") or "").strip(),
            "mr": str(d.get("mr") or "").strip()}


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
    if v == "ignore" and owner:
        d.update(verdict="answer", reply=d["reply"] or "ок")
        v = "answer"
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
        return bool(jira.search(f"key = {key} AND assignee = currentUser()", limit=1)) if hasattr(jira, "search") else False
    except Exception:  # noqa: BLE001
        return False


TASK_KIND = "task.run"


def task_busy(ctx, ticket: str) -> bool:
    """По тикету уже стоит/идёт задача task.run (любая — моя или из упоминания)."""
    return any(w["kind"] == TASK_KIND and w["key"].startswith(f"{ticket}#")
               for st in ("queued", "running") for w in ctx.ledger.work_items(st))


def work_prompt(prefix: str, label: str, mr: dict | None, tasks: str, repo) -> str:
    """Ход работы (тот же, что для комментариев Jira): правка в чекауте MR или работа на чтение."""
    where = (prompts.render("jira_comments.work_mr", mr=mr["id"], repo=repo,
                            rules=prompts.text("gitlab_comments.fix_rules"))
             if repo is not None else prompts.text("jira_comments.work_read"))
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
