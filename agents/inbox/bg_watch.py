"""Фон, запущенный ходом чата в треде GitLab (стенд replay s-…, A/B ab-…), — демон возвращается в тред сам.

Ход чата не ждёт сборку стенда (5–20 мин) и A/B (десятки минут): отвечает «запущено» с id. Раньше итог приходил,
только если человек переспросит; 24.11 оба стенда A/B navigation!426 упали через 5 мин, а тред висел на
«A/B запущен, пинговни через 15 минут».

Теперь: id фона, которые в ответе и ещё идут, запоминаются на тред (ledger bgwatch.<mr>#<тред>). Опрос
gitlab_chat смотрит их состояние (replay_tool.bg_state):
- что-то упало → ответ в тред без модели: что и с какой ошибкой (дальше решает человек);
- всё готово → продолжение хода той же сессии треда: «фон готов, продолжи» (A/B после стендов, разбор после A/B);
- идёт дольше WAIT_S → ответ «не дождался», слежение снято.
Продолжений на тред — не больше MAX_ROUNDS подряд (стенды → A/B → разбор), чтобы ходы не зациклились.
"""

from __future__ import annotations

import hashlib
import json
import time

PREFIX = "bgwatch."
WAIT_S = 4 * 3600
MAX_ROUNDS = 3


def _key(mr_id: str, thread: str) -> str:
    return f"{PREFIX}{mr_id}#{thread}"


def remember(ctx, item: dict, query: str, answer: str) -> list[str]:
    """Id фона из ответа, который ещё идёт → слежение за тредом. → id под слежением."""
    from ...services import replay_tool as R

    ids = sorted({m for m in R.BG_ID.findall(answer or "") if R.bg_state(m)[0] == "running"})
    if ctx.dry_run:
        return ids
    mr = item["mr"]
    key = _key(mr["id"], item["id"])
    if item.get("bg"):  # продолжение отработано: прежнее слежение снято, следим только за новым фоном
        ctx.ledger.del_state(key)
    if not ids:
        return ids
    prev = json.loads(ctx.ledger.get_state(key, "") or "{}")
    rounds = int((item.get("bg") or {}).get("round", 0))  # продолжение — следующий круг; новая команда — с нуля
    ctx.ledger.set_state(
        key,
        json.dumps(
            {
                "mr": mr,
                "thread": item["id"],
                "ids": sorted(set(ids) | set(prev.get("ids") or [])),
                "query": (item.get("bg") or {}).get("query") or query,
                "transcript": (item.get("transcript") or [])[-8:],
                "round": rounds,
                "at": time.time(),
            },
            ensure_ascii=False,
        ),
    )
    return ids


def due(ctx, trigger: str, seen=lambda key: False) -> list[dict]:
    """Проверить слежения: упавшее/просроченное — ответ в тред тут же; готовое — элементы продолжения для
    gitlab_chat.handle_one (тот же тред, та же сессия). seen(ключ дедупа glc) — продолжение уже отвечено."""
    from ...services import replay_tool as R

    gl = ctx.services.gitlab
    out = []
    for key, raw in ctx.ledger.states(PREFIX).items():
        try:
            w = json.loads(raw or "{}")
        except ValueError:
            ctx.ledger.del_state(key)
            continue
        if not w.get("ids"):
            ctx.ledger.del_state(key)
            continue
        st = {i: R.bg_state(i) for i in w["ids"]}
        running = [i for i, (s, _) in st.items() if s == "running"]
        failed = [t for s, t in st.values() if s == "failed"]
        ready = [t for s, t in st.values() if s == "ready"]
        mr, thread = w["mr"], w["thread"]
        late = running and time.time() - float(w.get("at") or 0) > WAIT_S
        if running and not late:
            continue
        if failed or late:  # без модели: факты из логов, решение — за человеком
            parts = ["фон, запущенный в этом треде, не дошёл до итога:"] + failed
            if late:
                parts.append(f"ещё идёт дольше {WAIT_S // 3600} ч, перестаю следить: {', '.join(running)}")
            if ready:
                parts.append("готово: " + "; ".join(r.splitlines()[0] for r in ready))
            parts.append("Что делать дальше — скажи в этом треде (например, после починки — повтори команду).")
            text = "\n\n".join(parts) + "\n\n" + getattr(gl, "AGENT_MARK", "")
            ctx.effect(
                "bg_watch reply",
                f"{mr['id']}#{thread}",
                lambda m=mr["id"], t=thread, x=text: gl.reply_thread(m, t, x, role="chat"),
                audit="gitlab_chat.bg_fail",
                detail=", ".join(w["ids"])[:60],
            )
            if not ctx.dry_run:
                ctx.ledger.del_state(key)
            continue
        rnd = int(w.get("round") or 0) + 1
        tag = hashlib.sha1(("|".join(w["ids"])).encode()).hexdigest()[:8]
        # слежение снимает сам ход продолжения (remember) — если Limit тика его отложил, оно не теряется
        if rnd > MAX_ROUNDS or seen(f"{mr['id']}#{thread}#bg-{tag}"):
            if rnd > MAX_ROUNDS:
                ctx.log.info(f"bg_watch: {mr['id']}#{thread} — {MAX_ROUNDS} продолжения подряд, дальше по команде")
            if not ctx.dry_run:
                ctx.ledger.del_state(key)
            continue
        done = "\n\n".join(r[:3000] for r in ready)
        out.append(
            {
                "mr": mr,
                "id": thread,
                "last_note_id": f"bg-{tag}",
                "text": (
                    f"{trigger} [демон, не человек] фон, который ты запустил в этом треде, готов:\n\n{done}\n\n"
                    f"Продолжи исходную задачу: «{w.get('query', '')}». Не спрашивай разрешения на шаги, о которых "
                    "уже договорились; если запустишь новый фон — назови его id в ответе, демон снова вернётся."
                ),
                "transcript": w.get("transcript") or [],
                "bg": {"round": rnd, "query": w.get("query", "")},
            }
        )
    return out
