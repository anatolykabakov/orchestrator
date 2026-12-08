"""Что брать: мои MR с открытыми тредами (wake / полный обход) и треды, ждущие меня."""

from __future__ import annotations

import re

from orchestrator.agents.inbox import core
from orchestrator.agents.inbox.gitlab.threads import _handed_key, _head_key, _origin, _seen_key


def _actionable(ctx, mr):
    """Треды, ждущие меня: открыт, последний коммент не мой, вердикт на этом состоянии не вынесен."""
    gl = ctx.services.gitlab
    me = gl.me()
    out = []
    trig = str(ctx.settings.get("chat.trigger", "@qwen")).lower()
    for t in gl.unresolved_threads(mr["id"]):
        decision = _owner_decision(ctx, mr, t, me)
        cmd = _open_command(t, me, trig)
        if cmd and core.seen(ctx, "fc_seen", f"{_origin(mr, t['id'])}#{cmd}"):
            cmd = ""
        answered = _answered(t, me) and not decision and not cmd
        moved = _head_moved(ctx, mr, t)
        if answered or (core.seen(ctx, "fc_seen", _seen_key(mr, t)) and not moved) or _qwen_command(ctx, t, me):
            continue
        if moved:
            t["head_moved"] = True
        if decision:
            t["owner_decision"] = True
        if cmd:
            t["command_id"] = cmd
        if _acknowledgement(t, me):
            # 23.11 (ревью сессий appware!377, ход 5): тред, где последнее — короткое «ок/спасибо/согласен» без
            # вопроса, давал ход модели на 6,8 тыс. знаков с итогом ignore; такое — мимо модели
            ctx.log.info(f"{mr['id']}: тред {t['id'][:8]} — одобрение без вопроса, пропускаю")
            core.mark(ctx, "fc_seen", _seen_key(mr, t))
            continue
        out.append(t)
    return out


def _open_command(t, me, trig: str) -> str:
    """id моей команды боту без триггера чата («Убери так же в tlr»), на которую правки по ревью ещё не ответили
    ('' — нет). 07.12 tsr!82: команда ждала, пока сессия задачи занята, а затем итог прошлого задания (роль chat)
    встал последним в тред — тред сочли отвеченным, просьба пропала."""
    from orchestrator.services.disclosure import is_ai, role_of

    for r in reversed(t.get("replies") or []):
        text = r.get("text") or ""
        if role_of(text) == "fix_comments":
            return ""
        if r.get("author") == me and not is_ai(text) and trig not in text.lower() and _to_bot(text):
            return str(r.get("id") or "")
    return ""


def _head_moved(ctx, mr, t) -> bool:
    """Тред отдан мне (human), а в MR с тех пор новый коммит: правка могла закрыть вопрос — снова триаж.
    08.12 tlr!61: Шубин «Зачем опция?» → human; опцию убрали заданием из tsr!82, тред остался без ответа."""
    at = ctx.ledger.get_state(_head_key(mr, t), "") or ""
    return bool(at and mr.get("sha") and at != mr["sha"] and ctx.ledger.get_state(_handed_key(mr, t), ""))


def _owner_decision(ctx, mr, t, me) -> bool:
    """Тред отдавали мне (вердикт human), и после этого последняя реплика — моя, без @qwen: это моё решение по
    треду — снова в триаж. Обычный мой ответ ревьюеру в неотданном треде — по-прежнему «отвечен» (_answered).
    07.12 tsr!82: Шубин «убрать сырой режим» → human (против тикета); мой ответ «согласен» до демона не доходил."""
    at = ctx.ledger.get_state(_handed_key(mr, t), "") or ""
    voice = t.get("last_voice") or ""
    mine = t.get("last_author") == me and not voice.startswith("ai:")
    return bool(at) and mine and str(t.get("last_note_id", "")) != at


_ACK = re.compile(
    r"(?i)^\W*(ок|ok|okay|lgtm|👍|✅|спасибо|thanks|thank you|thx|согласен|agreed|принято|понял|понятно|хорошо|"
    r"отлично|норм|супер|great|good|done|approve[d]?|апрув|resolved|решено)\b"
)


def _acknowledgement(t, me) -> bool:
    """Последняя реплика — чужое короткое одобрение без вопроса и просьбы."""
    notes = t.get("notes") or []
    last = notes[-1] if notes else {}
    body = str(last.get("body") or "").strip()
    if not body or last.get("author") == me or "?" in body or len(body) > 120:
        return False
    return bool(_ACK.match(body)) and not re.search(
        r"(?i)\b(но|but|however|только|please|пожалуйста|надо|нужно)\b", body
    )


def _qwen_command(ctx, t, me) -> bool:
    """Последняя реплика — моя команда агенту (@qwen) — её ведёт gitlab_chat, а не правки по ревью."""
    trig = str(ctx.settings.get("chat.trigger", "@qwen")).lower()
    # тред gitlab_comments (mr_model): первая реплика — author/text, дальше replies[{author, text}]; поля notes
    # там нет — 25.11 lmb!150: проверка читала notes, всегда видела пустой тред, и @qwen отвечали обе джобы
    replies = t.get("replies") or []
    if replies:
        author, body = replies[-1].get("author"), replies[-1].get("text")
    elif "text" in t:
        author, body = t.get("author"), t.get("text")
    else:
        notes = t.get("notes") or []
        last = notes[-1] if notes else {}
        author, body = last.get("author"), last.get("body")
    return author == me and trig in str(body or "").lower()


_COMMAND = re.compile(
    r"(?<![\w-])@?qwen\b|\?\s*$|^\s*(сделай|поправь|исправь|добавь|убери|удали|проверь|ответь|посмотри|перенеси|"
    r"переделай|верни|обнови|допиши|глянь|разберись)",
    re.I | re.M,
)


def _to_bot(text: str) -> bool:
    """Реплика владельца — команда/вопрос боту (а не ответ ревьюеру)."""
    return bool(_COMMAND.search(text or ""))


def _answered(t, me) -> bool:
    """Последнее слово в треде — за ассистентом? Реплики пользователя без подписи ИИ и ассистента ревью — ждут
    ответа, как реплики людей."""
    v = t.get("last_voice")
    if v is None:
        return t.get("last_author") == me
    if (
        t.get("last_author") == me
        and t.get("author") not in (me, None)
        and not v.startswith("ai:")
        and not _to_bot((t.get("replies") or [{}])[-1].get("text") or "")
    ):
        # 26.11 (ревью сессий appware!375): я сам ответил ревьюеру («Поправил в …») — бот писал в 5 тредов эхо
        # «Проверил: да, так и есть». Моя реплика в чужом треде без обращения к боту — ответ, не команда
        return True
    # последним ответил ассистент (правки по ревью, @qwen в треде, исполнитель правки) — тред отвечен; ассистент
    # ревью в моём MR не пишет. Иначе после ответа @qwen правки по ревью отвечали в тот же тред ещё раз (claude-plugins!8)
    return v.startswith("ai:") and v != "ai:review"


def select_my_mrs(ctx, _p):
    """Мои MR с открытыми тредами. Полный обход раз в 2 ч; между ними — только MR с новыми репликами
    (watch: mr.note / mr.new)."""
    from orchestrator.agents.care.events import wake

    gl = ctx.services.gitlab
    if gl.targets:  # явный --mr
        mrs = gl.open_mrs()
    else:
        g = wake.gate(ctx, "gitlab-comments")
        if g is None:
            return []
        full, keys = g
        mrs = gl.open_mrs(ctx.settings.get("review.projects", []) or None) if full else _by_id(ctx, gl, keys)
    return [m for m in mrs if m.get("mine") and any(not t.get("resolved") for t in m.get("threads", []))]


def wake_rest(ctx, mrs) -> None:
    """MR сверх лимита прогона — разбудить на следующий (событие уже снято, иначе ждали бы полного обхода)."""
    for m in mrs:
        _wake_again(ctx, m)


def _wake_again(ctx, mr) -> None:
    """Работа по MR осталась на следующий прогон — разбудить gitlab-comments по нему (agents/care/wake)."""
    from orchestrator.agents.care.events import wake

    wake.poke(ctx, "gitlab-comments", mr.get("id", ""))


def _by_id(ctx, gl, keys) -> list[dict]:
    """MR по id (детали и треды) — только те, по которым было событие."""
    out = []
    for k in sorted(keys):
        try:
            out.append(gl.get_mr(k))
        except Exception as e:  # noqa: BLE001 — один MR не роняет остальные
            ctx.log.info(f"{k}: MR не прочитан ({type(e).__name__})")
    return out
