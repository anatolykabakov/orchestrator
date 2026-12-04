"""Чат MM — контекст хода: лента канала и тред, карточка работы, накатная ветка, выбор сессии работы. Разрез mm.py по задачам — 27.11, ревью."""

from __future__ import annotations

import re

from orchestrator.services import units
from orchestrator.agents import prompts

from orchestrator.agents.inbox.mm_base import (  # noqa: F401
    _query,
    root_of,
)


def _posts_text(ctx, posts: list[dict]) -> str:
    """Посты → «автор: текст» (ассистент — «ассистент»), с потолком chat.thread_chars с конца."""
    from orchestrator.services.disclosure import is_ai

    text = "\n".join(
        f"{'ассистент' if is_ai(p['text']) else p.get('author', '?')}: {' '.join(p['text'].split())[:800]}"
        + _attached(p)
        for p in posts
    )
    cap = int(ctx.settings.get("chat.thread_chars", 8000))
    return "…" + text[-cap:] if len(text) > cap else text


def _attached(p: dict) -> str:
    """Вложения поста → « 📎 имя (размер, id …)»: модель видит, что приложили, и качает mm_download (03.12 —
    архив перф-трейсов Тимура в треде модель не видела вовсе)."""
    from orchestrator.services.files import _size

    return "".join(f" 📎 {f['name']} ({_size(f['size'])}, id {f['id']})" for f in p.get("files") or [])


def _channel_block(ctx, msg, mm) -> str:
    """Вызов — отдельное сообщение в канале («проанализируй проблему в чате»): контекст — лента канала до него
    (сообщения верхнего уровня за chat.channel_hours). 20.11: без неё бот выбрал сессию по каталогу (свой MR)
    вместо motion_planning из сообщений Даниила прямо над вызовом."""
    if not msg.get("channel_id") or msg.get("dm"):
        return ""
    ts = float(msg.get("ts") or 0)
    at = ts / 1000.0 if ts > 1e11 else ts
    if not at:
        return ""
    hours = float(ctx.settings.get("chat.channel_hours", 3))
    try:
        posts = mm.channel_posts(msg["channel_id"], at - hours * 3600)
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"chat: лента канала не прочитана ({type(e).__name__})")
        return ""
    posts = [p for p in posts if p["at"] < at and p.get("root_id", p["post_id"]) == p["post_id"]]
    text = _posts_text(ctx, posts[-int(ctx.settings.get("chat.channel_posts", 15)) :])
    return prompts.block(prompts.render("chat.channel", posts=text)) if text else ""


def _thread_block(ctx, msg) -> str:
    """Тред, где позвали (сообщения до вызова): «что тут решили / по мотивам треда» — раньше модель видела
    только текст запроса (план, этап 1, A3). Последние сообщения, длина ограничена. + вложения самого запроса."""
    own = _attached(msg)
    return _thread_posts(ctx, msg) + (prompts.block(f"Вложения запроса (скачать: mm_download):{own}") if own else "")


def _thread_posts(ctx, msg) -> str:
    root = root_of(msg)
    mm = ctx.services.mattermost
    if root == msg["post_id"]:
        return _channel_block(ctx, msg, mm)
    try:
        posts = mm.thread(root)
    except Exception as e:  # noqa: BLE001 — без треда ответ всё равно возможен
        ctx.log.info(f"chat: тред {root} не прочитан ({type(e).__name__})")
        return ""
    posts = [p for p in posts if p["post_id"] != msg["post_id"]]
    text = _posts_text(ctx, posts[-int(ctx.settings.get("chat.thread_posts", 30)) :])
    return prompts.block(prompts.render("chat.thread", posts=text)) if text else ""


HISTORY_Q = re.compile(
    r"(?i)почему|зачем|с какой стати|на каком основании|что (ты )?(сделал|поменял|правил|делал|менял)|как ты|"
    r"объясни|откуда (взял|это)|что было|по какой причине"
)


def _card(ctx, tgt: dict, ticket: str) -> str:
    """Карточка работы от кода (units.render: контекст, открытые пункты, события, треды) — вместо истории сессии."""
    u = ticket or units.unit(tgt.get("mr"))
    lines = units.render(ctx.ledger, u) if u else []
    return prompts.block(f"# КАРТОЧКА РАБОТЫ {u}\n" + "\n".join(lines)) if lines else ""


def _ride_branch(ctx, msg, *texts: str, root_only: bool = False) -> str:
    """Накатная ветка (test/… | temp/…) из текстов (действие, сообщение), иначе из треда — весь тред или его корень
    (пост «Сборка на накат»)."""
    from orchestrator.agents.care.ride import ride_pin

    branch = ride_pin.branch_of(*texts)
    if branch or (root_only and root_of(msg) == msg["post_id"]):
        return branch
    mm = ctx.services.mattermost
    try:
        posts = mm.thread(root_of(msg))
    except Exception as e:  # noqa: BLE001
        ctx.log.info(f"chat: тред {root_of(msg)} не прочитан ({type(e).__name__})")
        posts = []
    return ride_pin.branch_of(*texts, *[p["text"] for p in (posts[:1] if root_only else posts)])


def _ride_facts(ctx, msg, query: str) -> str:
    """Тред про накатную ветку (ветка в сообщении или в корне треда — пост «Сборка на накат») → факты о ней кодом:
    коммиты против master в обе стороны, пины против master и прошлого наката, открытые MR в ветку. 17.11:
    «саммари ветки против мастера» модель сравнила с точкой ответвления (19 коммитов master не заметила) и
    сказала «парковки нет», не увидев открытый MR парковки в ветку."""
    from orchestrator.agents.care.ride import ride_pin

    branch = _ride_branch(ctx, msg, query, root_only=True)
    if not branch:
        return ""
    try:
        return prompts.block(ride_pin.facts(ctx, branch))
    except Exception as e:  # noqa: BLE001 — без фактов ответ всё равно возможен
        ctx.log.info(f"chat: факты о {branch} не собраны ({type(e).__name__}: {str(e)[:120]})")
        return ""


def _target(ctx, msg, query: str) -> dict:
    """Сессия для @qwen: ссылка в сообщении/треде → привязка треда → ход по каталогу (chat.route, по умолч. вкл).
    → {key, skey, mr, ticket, label, where, warm}. Холодная сессия задачи (ещё не открыта) — ход в треде с
    подсказкой «связано с …»: восстановление контекста — минуты, чат так долго не ждёт."""
    from orchestrator.agents.inbox import mention, sessions

    root = root_of(msg)
    try:
        cat, index = sessions.catalog(ctx)
        # привязка треда — подсказка, а не решение: следующий вопрос в треде бывает о другом (20.11: тред, где бот
        # ответил про LMB!182, спросили про motion_planning — привязка снова увела в LMB!182)
        key = sessions.resolve(ctx, msg, mention.thread_posts(ctx, msg), index, bind=False)
        b = sessions.bound(ctx, msg.get("root_id") or msg["post_id"])
        b = b if b in index else ""
        if not key and index and ctx.settings.get("chat.route", True):
            route = sessions.route(
                ctx,
                ctx.services.opencode,
                who="владелец",
                thread=_thread_block(ctx, msg),
                query=query,
                cat=cat,
                owner=True,
                bound_to=b,
            )
            key = str(route.get("session") or "").strip()
        elif not key:
            key = b
    except Exception as e:  # noqa: BLE001 — без выбора сессии отвечаем в треде, как раньше
        ctx.log.info(f"chat: сессия не выбрана ({type(e).__name__}: {e})"[:200])
        index, key = {}, ""
    tgt = sessions.target(index, key, msg)
    mr, ticket = tgt["mr"], tgt["ticket"]
    tgt["warm"] = bool(tgt["key"]) and bool(ctx.ledger.get_state(tgt["skey"], ""))
    tgt["where"] = ""
    if mr or ticket:
        what = f"MR {mr['id']} «{mr.get('title', '')}» (ветка {mr.get('branch', '')})" if mr else f"задача {ticket}"
        if mr and ticket:
            what += f", тикет {ticket}"
        warm = "" if tgt["warm"] else " " + prompts.text("chat.where_cold").strip()
        tgt["where"] = prompts.render("chat.where", what=what, warm=warm)
    sessions.remember_thread(ctx, root, text=_query(ctx, msg), session=tgt["key"] or f"thread:{root}")
    if mr or ticket:  # тред по моей работе — слежу за ним (inbox/follow): что пишут без @ — в карточку
        from orchestrator.agents.inbox import follow

        follow.follow(ctx, root, units.unit(mr, ticket), msg.get("channel_id", ""))
    return tgt
